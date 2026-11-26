"""Unwrap the rebuilt body and outfit into one atlas and paint it from the high-poly.

    blender --background body-v2/amber-body.blend --python tools/amber_texture.py -- \
        smart-seam/amber-smart-albedo.png body-v2

The atlas keeps the head where its UVs already point (top right), puts the
torso and arms top left, the legs bottom left and the outfit bottom right.
Writes body-v2/amber-atlas.png and saves the blend with the textured material.
"""

import math
from pathlib import Path
import sys

import bmesh
import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.geometry import barycentric_transform
import numpy as np

SIZE = 2048
# Quadrants as (u, v) of the lower left corner.
TORSO, LEGS, OUTFIT, HEAD = (0, .5), (0, 0), (.5, 0), (.5, .5)
# A small corner of the outfit quadrant holds flat colours for the inside of cloth.
PATCHES = {'brown': ((.986, .004), (46, 33, 26)), 'charcoal': ((.986, .020), (27, 28, 29)),
           'leather': ((.986, .036), (34, 31, 29)), 'silver': ((.986, .052), (142, 144, 140))}
# Straps too thin to paint from the high-poly take one colour throughout.
PLAIN = {'ThighBand': 'leather', 'Garter0': 'leather', 'Garter1': 'leather', 'GarterTip0': 'silver',
         'GarterTip1': 'silver', 'LBootTop': 'charcoal', 'RBootTop': 'charcoal'}
LINED = {'CoatTails': 'brown', 'FrontFlap': 'charcoal', 'CowlFront': 'charcoal',
         'CowlBack': 'charcoal'}


def only(objects, active):
    for obj in bpy.context.view_layer.objects:
        obj.select_set(False)
    for obj in objects:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = active


def unwrap(objects, corner, faces=None):
    """Project the chosen faces into one quadrant, keeping their texel proportions."""
    only(objects, objects[0])
    bpy.context.scene.tool_settings.mesh_select_mode = (False, False, True)
    bpy.ops.object.mode_set(mode='EDIT')
    for obj in objects:
        bm = bmesh.from_edit_mesh(obj.data)
        for element in (*bm.faces, *bm.edges, *bm.verts):
            element.select = False
        bm.faces.ensure_lookup_table()
        for face in bm.faces:
            if faces is None or face.index in faces[obj.name]:
                face.select_set(True)
        bmesh.update_edit_mesh(obj.data)
    bpy.context.scene.tool_settings.use_uv_select_sync = False
    bpy.ops.uv.select_all(action='SELECT')
    bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=.004, area_weight=0.0)
    bpy.ops.uv.select_all(action='SELECT')
    bpy.ops.uv.pack_islands(rotate=True, margin=.004)
    bpy.ops.object.mode_set(mode='OBJECT')
    for obj in objects:
        layer = obj.data.uv_layers['UVMap'].uv
        for polygon in obj.data.polygons:
            if faces is not None and polygon.index not in faces[obj.name]:
                continue
            for loop in polygon.loop_indices:
                u, v = layer[loop].vector
                layer[loop].vector = (corner[0] + u * .5 * .985 + .002, corner[1] + v * .5 * .985 + .002)


def line_inside(obj, colour):
    """Point the faces that look inward at a flat colour."""
    mesh = obj.data
    source = [k.co for k in mesh.shape_keys.key_blocks['Amber source pose'].data]
    layer = mesh.uv_layers['UVMap'].uv
    (u, v), _ = PATCHES[colour]
    count = 0
    for polygon in mesh.polygons:
        ids = list(polygon.vertices)
        centre = sum((source[i] for i in ids), Vector()) / len(ids)
        normal = (source[ids[1]] - source[ids[0]]).cross(source[ids[-1]] - source[ids[0]]).normalized()
        toward_axis = Vector((-centre.x, .035 - centre.y, 0)).normalized()
        if normal.dot(toward_axis) > .35:
            for corner, loop in enumerate(polygon.loop_indices):
                layer[loop].vector = (u + .004 * (corner % 2), v + .004 * (corner // 2))
            count += 1
    return count


def proxy(obj, tree):
    """A copy in the source pose to bake onto; the body is drawn tight to the high-poly."""
    mesh = obj.data.copy()
    copy = bpy.data.objects.new('BAKE-' + obj.name, mesh)
    bpy.context.scene.collection.objects.link(copy)
    points = [k.co.copy() for k in mesh.shape_keys.key_blocks['Amber source pose'].data]
    copy.shape_key_clear()
    for vertex, point in zip(mesh.vertices, points):
        vertex.co = point
    mesh.update()
    if tree is None:
        return copy
    links = [[] for _ in mesh.vertices]
    for edge in mesh.edges:
        a, b = edge.vertices
        links[a].append(b)
        links[b].append(a)
    for rounds in (6, 4, 2, 1):
        mesh.update()
        normals = [v.normal.copy() for v in mesh.vertices]
        shift, known = [], []
        for vertex, normal in zip(mesh.vertices, normals):
            origin = vertex.co - normal * .025
            hit, hit_normal, _, _ = tree.ray_cast(origin, normal, .06)
            good = hit is not None and hit_normal.dot(normal) > .45 and (hit - vertex.co).length < .022
            shift.append(hit - vertex.co if good else Vector())
            known.append(good)
        for _ in range(rounds):
            average = [sum((shift[j] for j in links[i]), Vector()) / max(1, len(links[i])) for i in range(len(shift))]
            shift = [shift[i].lerp(average[i], .5) if known[i] else average[i] for i in range(len(shift))]
        for vertex, move in zip(mesh.vertices, shift):
            vertex.co += move * .8
    mesh.update()
    return copy


class HighColour:
    """The high-poly's base colour at the surface point closest to a position."""

    def __init__(self, high):
        deps = bpy.context.evaluated_depsgraph_get()
        mesh = bpy.data.meshes.new_from_object(high.evaluated_get(deps), depsgraph=deps)
        mesh.transform(high.matrix_world)
        mesh.calc_loop_triangles()
        layer = mesh.uv_layers['UVMap'].uv
        self.points = [v.co.copy() for v in mesh.vertices]
        self.faces = [tuple(t.vertices) for t in mesh.loop_triangles]
        self.uvs = [tuple(layer[i].vector.to_3d() for i in t.loops) for t in mesh.loop_triangles]
        self.tree = BVHTree.FromPolygons(self.points, self.faces)
        # The source texture itself; the face repair on top of it only concerns the head.
        image = next(i for i in bpy.data.images if i.name.endswith('basecolor.jpg'))
        self.width, self.height = image.size
        self.pixels = pixels_of(image)

    def at(self, point, normal, outside, inside):
        """The colour seen looking down the normal; the closest point when nothing is hit."""
        start, travelled, reach = point + normal * outside, 0.0, outside + inside
        while travelled < reach:
            hit, hit_normal, index, distance = self.tree.ray_cast(start, -normal, reach - travelled)
            if hit is None:
                break
            if hit_normal.dot(normal) > .1:
                return self.colour(hit, index)
            travelled += distance + 1e-4
            start = hit - normal * 1e-4
        hit, hit_normal, index, _ = self.tree.find_nearest(point)
        return self.colour(hit, index)

    def tone(self, around, spread=.012):
        """The median colour of the high-poly near a point."""
        samples = []
        for dx in range(-3, 4):
            for dz in range(-3, 4):
                point = around + Vector((dx, 0, dz)) * (spread / 3)
                hit, _, index, _ = self.tree.find_nearest(point)
                samples.append(self.colour(hit, index))
        return np.median(np.array(samples), axis=0)

    def skin_tone(self):
        """The typical colour of her bare right upper arm."""
        samples = []
        for step in range(40):
            point = Vector((-.24 - .001 * step, 0, 1.335))
            hit, _, index, _ = self.tree.find_nearest(point + Vector((0, -.06, 0)))
            samples.append(self.colour(hit, index))
        samples = np.array(samples)
        bright = samples[samples.sum(1) >= np.percentile(samples.sum(1), 85)]
        return np.median(bright, axis=0)

    def colour(self, hit, index):
        a, b, c = (self.points[i] for i in self.faces[index])
        uv = barycentric_transform(hit, a, b, c, *self.uvs[index])
        x = min(self.width - 1, max(0, int(uv.x * self.width)))
        y = min(self.height - 1, max(0, int(uv.y * self.height)))
        return self.pixels[y, x, :3]


def paint(obj, positions, normals, colour_of, colour, done):
    """Fill every texel of the object's UVs from the high-poly, via its source-pose positions."""
    mesh = obj.data
    mesh.calc_loop_triangles()
    layer = mesh.uv_layers['UVMap'].uv
    for triangle in mesh.loop_triangles:
        a, b, c = (np.array(layer[i].vector) * SIZE for i in triangle.loops)
        area = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        if abs(area) < 1e-6:
            continue
        p, q, r = (positions[i] for i in triangle.vertices)
        np_, nq, nr = (normals[i] for i in triangle.vertices)
        low = np.floor(np.minimum(np.minimum(a, b), c)).astype(int).clip(0, SIZE - 1)
        high = np.ceil(np.maximum(np.maximum(a, b), c)).astype(int).clip(0, SIZE - 1)
        for y in range(low[1], high[1] + 1):
            for x in range(low[0], high[0] + 1):
                if done[y, x]:
                    continue
                u = ((x + .5 - a[0]) * (c[1] - a[1]) - (y + .5 - a[1]) * (c[0] - a[0])) / area
                v = ((b[0] - a[0]) * (y + .5 - a[1]) - (b[1] - a[1]) * (x + .5 - a[0])) / area
                if u < -.03 or v < -.03 or u + v > 1.03:
                    continue
                colour[y, x] = colour_of(p + (q - p) * u + (r - p) * v,
                                         (np_ + (nq - np_) * u + (nr - np_) * v).normalized())
                done[y, x] = True


def pixels_of(image):
    data = np.empty(image.size[0] * image.size[1] * 4, dtype=np.float32)
    image.pixels.foreach_get(data)
    return data.reshape(image.size[1], image.size[0], 4)


def fill(colour, known, rounds):
    """Spread painted texels outward past the island edges."""
    colour, known = colour.copy(), known.copy()
    for _ in range(rounds):
        if known.all():
            break
        total = np.zeros_like(colour)
        count = np.zeros(known.shape, dtype=np.float32)
        for axis, step in ((0, 1), (0, -1), (1, 1), (1, -1)):
            near = np.roll(known, step, axis)
            total += np.roll(colour, step, axis) * near[..., None]
            count += near
        grow = ~known & (count > 0)
        colour[grow] = total[grow] / count[grow, None]
        known |= grow
    return colour


def run(head_atlas, output):
    scene = bpy.context.scene
    bpy.context.view_layer.layer_collection.children['参考高模'].hide_viewport = False
    high = bpy.data.objects['GEO-Amber-High']
    high.hide_viewport = high.hide_render = False
    bpy.data.collections['参考高模'].hide_render = False
    body, head = bpy.data.objects['GEO-Amber-Body'], bpy.data.objects['GEO-Amber-Head']
    clothes = sorted((o for o in bpy.data.objects if o.name.startswith('CLO-')), key=lambda o: o.name)
    rig = bpy.data.objects['RIG-Amber-Scout']
    rig.data.pose_position = 'REST'
    for obj in (body, *clothes):
        obj.show_wire = False
        if 'UVMap' not in obj.data.uv_layers:
            obj.data.uv_layers.new(name='UVMap')
        obj.data.uv_layers.active = obj.data.uv_layers['UVMap']
        if obj.data.shape_keys:
            obj.active_shape_key_index = 0
    if head.data.uv_layers.active.name != 'UVMap':
        head.data.uv_layers.active.name = 'UVMap'

    names = [g.name for g in body.vertex_groups]
    legs = {v.index for v in body.data.vertices
            if sum(g.weight for g in v.groups if names[g.group][1:].startswith(('Leg', 'Shin', 'Foot', 'Toe'))) > .5}
    leg_faces = {p.index for p in body.data.polygons if sum(i in legs for i in p.vertices) * 2 > len(p.vertices)}
    unwrap([body], TORSO, {body.name: {p.index for p in body.data.polygons} - leg_faces})
    unwrap([body], LEGS, {body.name: leg_faces})
    unwrap(clothes, OUTFIT)
    lined = sum(line_inside(o, LINED[o.name[len('CLO-Amber-'):]]) for o in clothes
                if o.name[len('CLO-Amber-'):] in LINED)

    deps = bpy.context.evaluated_depsgraph_get()
    mesh = bpy.data.meshes.new_from_object(high.evaluated_get(deps), depsgraph=deps)
    mesh.calc_loop_triangles()
    tree = BVHTree.FromPolygons([high.matrix_world @ v.co for v in mesh.vertices],
                                [list(t.vertices) for t in mesh.loop_triangles])
    lookup = HighColour(high)
    colour = np.zeros((SIZE, SIZE, 3), dtype=np.float32)
    done = np.zeros((SIZE, SIZE), dtype=bool)
    # Her bare thighs are painted clean: the straps over them are geometry.
    skin = lookup.skin_tone()
    boot = np.array((.075, .072, .070), dtype=np.float32)

    light = Vector((-.35, -.7, .6)).normalized()

    def bare(normal):
        return np.minimum(1.0, skin * (.97 + .08 * max(0.0, normal.dot(light))))

    def body_colour(point, normal):
        if (-.34 < point.x < -.150 and point.z > 1.265) or (-.168 < point.x < -.128 and point.z > 1.338):
            return bare(normal)  # her right upper arm; the source texture has seams here
        if .776 < point.z <= .800 and abs(point.x) < .19:
            return boot  # under the boot's turned top
        if .874 <= point.z < .905 and abs(point.x) < .19:
            return boot  # the hem of her shorts
        if .800 < point.z < .874 and abs(point.x) < .19:
            return bare(normal)
        return lookup.at(point, normal, .012, .025)

    body_proxy = proxy(body, tree)
    paint(body, [v.co.copy() for v in body_proxy.data.vertices], [v.normal.copy() for v in body_proxy.data.vertices],
          body_colour, colour, done)
    bpy.data.objects.remove(body_proxy)
    for obj in clothes:
        plain = PLAIN.get(obj.name[len('CLO-Amber-'):])
        if plain:
            layer = obj.data.uv_layers['UVMap'].uv
            for polygon in obj.data.polygons:
                for corner, loop in enumerate(polygon.loop_indices):
                    (u, v), _ = PATCHES[plain]
                    layer[loop].vector = (u + .003 * (corner % 2), v + .003 * (corner // 2 % 2))
            continue
        stand_in = proxy(obj, None)
        if obj.name == 'CLO-Amber-Cowl':
            # The wrap has no counterpart to sample: scarf cloth with painted folds.
            cloth = lookup.tone(Vector((0, -.12, 1.315)))

            def folds(point, normal, cloth=cloth):
                return cloth * (.72 + .36 * max(0.0, math.sin(point.z * 330 + point.x * 55)) ** 2)

            paint(obj, [v.co.copy() for v in stand_in.data.vertices],
                  [v.normal.copy() for v in stand_in.data.vertices], folds, colour, done)
            bpy.data.objects.remove(stand_in)
            continue
        paint(obj, [v.co.copy() for v in stand_in.data.vertices], [v.normal.copy() for v in stand_in.data.vertices],
              lambda point, normal: lookup.at(point, normal, .016, .03), colour, done)
        bpy.data.objects.remove(stand_in)
    print('texels painted', int(done.sum()))
    colour = fill(colour, done, rounds=6)  # a margin around the islands
    colour[~done & (colour.sum(-1) == 0)] = .012
    image = bpy.data.images.new('Amber atlas', SIZE, SIZE, alpha=True)
    atlas = np.ones((SIZE, SIZE, 4), dtype=np.float32)
    atlas[..., :3] = colour
    source = bpy.data.images.load(str(head_atlas))
    source.scale(SIZE, SIZE)
    half = SIZE // 2
    atlas[half:, half:] = pixels_of(source)[half:, half:]  # rows run bottom up
    for (u, v), colour in PATCHES.values():
        x, y = int(u * SIZE) - 6, int(v * SIZE) - 6
        atlas[max(0, y):y + 22, x:x + 22] = (*[c / 255 for c in colour], 1)
    atlas[..., 3] = 1
    image.pixels.foreach_set(atlas.ravel())
    image.filepath_raw = str(output / 'amber-atlas.png')
    image.file_format = 'PNG'
    image.save()
    image.pack()

    surface = bpy.data.materials.new('Amber')
    surface.use_nodes = True
    nodes = surface.node_tree.nodes
    shader = next(n for n in nodes if n.type == 'BSDF_PRINCIPLED')
    shader.inputs['Roughness'].default_value = .55
    texture = nodes.new('ShaderNodeTexImage')
    texture.image = image
    surface.node_tree.links.new(texture.outputs['Color'], shader.inputs['Base Color'])
    nodes.active = texture
    for obj in (body, head, *clothes):
        obj.data.materials.clear()
        obj.data.materials.append(surface)
        for polygon in obj.data.polygons:
            polygon.material_index = 0

    high.hide_viewport = high.hide_render = False
    bpy.context.view_layer.layer_collection.children['参考高模'].hide_viewport = True
    rig.data.pose_position = 'POSE'
    rig.show_in_front = True
    rig.hide_set(True)  # reviewing the outfit; the eye icon in the outliner brings the bones back
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type == 'VIEW_3D':
                area.spaces.active.shading.type = 'SOLID'
                area.spaces.active.shading.color_type = 'TEXTURE'
                area.spaces.active.shading.light = 'FLAT'  # the painted texture carries its own shading
    scene.render.engine = 'BLENDER_WORKBENCH'
    for obj in bpy.context.view_layer.objects:
        obj.select_set(False)
    bpy.context.view_layer.objects.active = rig
    print('lining faces', lined, 'atlas', image.size[:])
    bpy.context.preferences.filepaths.save_version = 0
    bpy.ops.wm.save_mainfile()


if __name__ == '__main__':
    run(*(Path(arg).resolve() for arg in sys.argv[sys.argv.index('--') + 1:]))
