"""Build a geometry-labelled planning model from a frozen execution runtime."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np

from .assets import ConversionError, fingerprint
from .scene import official_pose
from .urdf import set_origin


def _link(body: int) -> str:
    return f'runtime_body_{body}'


def _set_runtime_origin(joint, transform):
    # Canonicalize measured frame noise (including signed zero) before
    # computing RPY, so equivalent rotations serialize on the same branch.
    set_origin(joint, np.round(transform, 12) + 0.0)


def _fixed(xml, name, parent, child, transform):
    joint = ET.SubElement(xml, 'joint', name=name, type='fixed')
    ET.SubElement(joint, 'parent', link=parent)
    ET.SubElement(joint, 'child', link=child)
    _set_runtime_origin(joint, np.asarray(transform))


def _geometry(entry: dict, folder: Path) -> tuple[ET.Element, str]:
    """Keep the collision frame separate so fitted spheres are reusable."""
    node = ET.Element('geometry')
    kind, size = entry['kind'], entry['size']
    shape = {k: entry[k] for k in ('kind', 'size', 'file_path') if k in entry}
    key = fingerprint(shape)
    if kind == 'box':
        ET.SubElement(node, 'box', size=' '.join(str(2 * x) for x in size))
    elif kind == 'sphere':
        ET.SubElement(node, 'sphere', radius=str(size[0]))
    elif kind == 'cylinder':
        ET.SubElement(node, 'cylinder', radius=str(size[0]), length=str(2 * size[1]))
    elif kind == 'mesh':
        ET.SubElement(node, 'mesh', filename=entry['file_path'])
    elif kind in {'capsule', 'ellipsoid'}:
        import trimesh
        path = folder / f'{key}.obj'
        if not path.exists():
            if kind == 'capsule':
                mesh = trimesh.creation.capsule(height=2 * size[1], radius=size[0])
                # trimesh versions differ on whether the capsule is centred.
                mesh.apply_translation(-mesh.bounds.mean(axis=0))
            else:
                mesh = trimesh.creation.icosphere(subdivisions=3)
                mesh.apply_scale(size)
            mesh.export(path)
        ET.SubElement(node, 'mesh', filename=str(path))
    else:
        raise ConversionError(f'Unsupported robot runtime geometry: {kind}')
    return node, key


def _add_sphere_geometry(link, spheres):
    for sphere in spheres:
        for tag in ('collision', 'visual'):
            element = ET.SubElement(link, tag)
            local = np.eye(4)
            local[:3, 3] = sphere['center']
            set_origin(element, local)
            shape = ET.SubElement(element, 'geometry')
            ET.SubElement(shape, 'sphere', radius=str(sphere['radius']))


PAYLOAD_LINK = 'runtime_payload'
DEFAULT_PAYLOAD_CAPACITY = 128


def _payload_spheres(runtime, mount):
    bodies = {b['id']: b for b in runtime['bodies']}
    held = set(runtime['payload_bodies'])
    spheres, geom_ids = [], []
    for geom in runtime['geometries']:
        if not geom['robot'] or geom['body'] not in held:
            continue
        # Compose from the grasp frame. The measured world pose of the held
        # root can drift after grasp and must never enter this transform.
        transform = np.asarray(geom['matrix'])
        body = geom['body']
        while body != mount['body']:
            transform = np.asarray(bodies[body]['matrix']) @ transform
            body = bodies[body]['parent']
        transform = np.asarray(mount['matrix']) @ transform
        for sphere in geom['spheres']:
            center = transform[:3, :3] @ sphere['center'] + transform[:3, 3]
            spheres.append([*center.tolist(), sphere['radius']])
            geom_ids.append(geom['id'])
    return spheres, geom_ids


def update_runtime_poses(previous, current, converted, edits):
    """Update dynamic fields of a live proxy model, or request full conversion."""
    if not converted.get('live_attachment'):
        return None
    fixed = dict(converted['live_attachment']['fixed_transforms'])
    moved = set()
    for path, *_ in edits:
        field = path[0]
        if field in {'joints', 'tcp_world', 'body_world', 'state_signature', 'policy'}:
            continue
        if field == 'base_world':
            moved.update(i for i, g in enumerate(current['geometries']) if not g['robot'])
        elif field == 'geometries' and len(path) == 3 and path[2] == 'matrix':
            index = path[1]
            if index >= len(current[field]) or current[field][index]['robot']:
                return None
            moved.add(index)
        elif field == 'bodies' and len(path) == 3 and path[2] == 'matrix':
            index = path[1]
            if index >= min(len(current[field]), len(previous[field])):
                return None
            body = current[field][index]
            before = previous[field][index]
            if 'matrix' not in body or 'matrix' not in before:
                return None
            if body['id'] in current['payload_bodies']:
                # Payload child transforms feed sphere centres without rounding.
                # The root always uses the measured grasp mount instead.
                if body['id'] != current['planning_mount']['body']:
                    return None
                continue
            name = _link(body['id'])
            pose = np.round(body['matrix'], 12)
            if name in fixed:
                fixed[name] = pose.tolist()
            elif not np.array_equal(pose, np.round(before['matrix'], 12)):
                # A changed kinematic link or payload frame requires conversion.
                return None
        else:
            return None
    inv_base = np.linalg.inv(current['base_world'])
    world = converted['world']
    if moved:
        world = {kind: dict(items) for kind, items in world.items()}
        for index in moved:
            geom = current['geometries'][index]
            name = f"runtime_obstacle_{geom['id']}"
            if name not in world.get('cuboid', {}):
                return None
            world['cuboid'][name] = {**world['cuboid'][name],
                'pose': official_pose(inv_base @ np.asarray(geom['matrix']))}
    return {**converted, 'world': world, 'base_world': current['base_world'],
            'positions': dict(zip(current['joint_names'], current['joints'])),
            'current_tool_pose': official_pose(inv_base @ np.asarray(current['tcp_world'])),
            'collision_policy': current['policy'],
            'live_attachment': {**converted['live_attachment'], 'fixed_transforms': fixed}}


def convert_runtime(snapshot: dict, cache_dir, *, min_payload_capacity=DEFAULT_PAYLOAD_CAPACITY) -> dict:
    """Produce the same worker contract as the asset-based SceneConverter."""
    runtime = snapshot['_runtime_collision']
    if runtime.get('schema_version') != 1 or runtime['policy'].get('schema_version') != 1:
        raise ConversionError('Unsupported runtime collision-policy schema')
    cache = Path(cache_dir)
    folder = cache / 'runtime_geometry'
    folder.mkdir(parents=True, exist_ok=True)
    xml = ET.Element('robot', name='runtime_collision_assembly')
    mount = runtime.get('planning_mount') if not runtime.get('fixed_simulation_scene') else None
    live = None
    held = set(runtime['payload_bodies'])
    if mount and runtime.get('planning_proxy'):
        balls, ids = _payload_spheres(runtime, mount)
        capacity = max(min_payload_capacity, 1 << max(0, len(balls) - 1).bit_length())
        live = {'capacity': capacity, 'spheres': balls, 'geom_ids': ids, 'fixed_transforms': {}}
        # Keep the complete kinematic chain of the tool and active joints in
        # the model. Passive finger branches are updated on the same GPU FK.
        parents = {b['id']: b['parent'] for b in runtime['bodies']}
        static = set(runtime['arm_bodies'])
        for body_id in [runtime['tcp_body'], *(b['id'] for b in runtime['bodies'] if 'joint_name' in b)]:
            while body_id is not None:
                static.add(body_id)
                body_id = parents[body_id]
    for body in runtime['bodies']:
        if live and body['id'] in held:
            continue
        name = _link(body['id'])
        ET.SubElement(xml, 'link', name=name)
        if body['parent'] is None:
            continue
        parent = _link(body['parent'])
        transform = np.round(np.asarray(body['matrix']), 12)
        if live and body['id'] not in static:
            live['fixed_transforms'][name] = transform.tolist()
            transform = np.eye(4)
        if 'joint_name' not in body:
            _fixed(xml, f'{name}_mount', parent, name, transform)
        else:
            pivot = name + '_pivot'
            ET.SubElement(xml, 'link', name=pivot)
            joint = ET.SubElement(xml, 'joint', name=body['joint_name'], type=body['kind'])
            ET.SubElement(joint, 'parent', link=parent)
            ET.SubElement(joint, 'child', link=pivot)
            _set_runtime_origin(joint, transform)
            ET.SubElement(joint, 'axis', xyz=' '.join(map(str, body['axis'])))
            ET.SubElement(joint, 'limit', lower=str(body['limit'][0]), upper=str(body['limit'][1]),
                          effort='1000', velocity='3.14')
            _fixed(xml, name + '_pivot_mount', pivot, name, np.linalg.inv(body['pivot']))
    ET.SubElement(xml, 'link', name='curobo_tcp')
    _fixed(xml, 'curobo_tcp_fixed', _link(runtime['tcp_body']), 'curobo_tcp', runtime['tcp_local'])
    world, geometry_links, shape_keys, world_geoms, primitive_spheres = {}, {}, {}, {}, {}
    base_inverse = np.linalg.inv(runtime['base_world'])
    for geom in runtime['geometries']:
        ident = int(geom['id'])
        if live and geom['robot'] and geom['body'] in held:
            continue
        if geom['robot']:
            name = f'runtime_geom_{ident}'
            if live:
                name = 'runtime_source_' + '_'.join(map(str, sorted(geom['source_geoms'])))
            link = ET.SubElement(xml, 'link', name=name)
            if geom['kind'] == 'sphere_set':
                spheres = geom['spheres']
                if live:
                    # Inverting measured world transforms introduces sub-picometre
                    # noise when a proxy is regenerated at a different arm pose.
                    values = np.array([[*s['center'], s['radius']] for s in spheres])
                    values = np.round(np.round(values, 12), 9) + 0.
                    spheres = [{'center': v[:3].tolist(), 'radius': float(v[3])} for v in values]
                key = fingerprint(spheres)
                primitive_spheres[name] = deepcopy(spheres)
                if not live:
                    _add_sphere_geometry(link, spheres)
            else:
                node, key = _geometry(geom, folder)
                for tag in ('collision', 'visual'):
                    ET.SubElement(link, tag).append(deepcopy(node))
            _fixed(xml, name + '_mount', _link(geom['body']), name, geom['matrix'])
            geometry_links[name], shape_keys[name] = ident, key
            if geom['kind'] == 'sphere':
                primitive_spheres[name] = [{'center': [0., 0., 0.], 'radius': float(geom['size'][0])}]
        else:
            name = f'runtime_obstacle_{ident}'
            transform = base_inverse @ np.asarray(geom['matrix'])
            kind, size = geom['kind'], geom['size']
            pose = official_pose(transform)
            if kind == 'box':
                world.setdefault('cuboid', {})[name] = {'pose': pose, 'dims': [2*x for x in size]}
            elif kind == 'plane':
                # An infinite plane cannot be replaced by a finite box without changing policy.
                raise ConversionError('Infinite runtime collision planes require an explicit bounded scene collider')
            elif kind in {'sphere', 'cylinder'}:
                item = {'pose': pose, 'radius': size[0]}
                if kind != 'sphere':
                    item['height'] = 2 * size[1]
                world.setdefault(kind, {})[name] = item
            else:
                node, _ = _geometry(geom, folder)
                path = node.find('mesh').get('filename')
                world.setdefault('mesh', {})[name] = {'pose': pose, 'file_path': path}
            world_geoms[name] = ident
    if live:
        ET.SubElement(xml, 'link', name=PAYLOAD_LINK)
        _fixed(xml, 'runtime_payload_mount', _link(mount['parent']), PAYLOAD_LINK, np.eye(4))
        # One permanently disabled extra sphere masks exempt self-check rows.
        primitive_spheres[PAYLOAD_LINK] = [
            {'center': [0., 0., 0.], 'radius': .001} for _ in range(live['capacity'] + 1)]
        shape_keys[PAYLOAD_LINK] = str(live['capacity'])
        geometry_links[PAYLOAD_LINK] = -1
    if not geometry_links:
        raise ConversionError('Runtime robot has no collision geometry')
    text = ET.tostring(xml, encoding='unicode')
    key = fingerprint([text, shape_keys]) if live else fingerprint(text)
    directory = cache / 'robots' / key
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'assembly.urdf'
    if not path.exists():
        if live:
            for link in xml.findall('link'):
                name = link.get('name')
                if name in primitive_spheres and name != PAYLOAD_LINK and not len(link):
                    _add_sphere_geometry(link, primitive_spheres[name])
            text = ET.tostring(xml, encoding='unicode')
        path.write_text(text, encoding='utf-8')
    limits = {b['joint_name']: b['limit'] for b in runtime['bodies'] if 'joint_name' in b}
    result = {'robot_key': key, 'robot_dir': str(directory), 'urdf': str(path),
        'base_link': _link(runtime['root']), 'tool_frame': 'curobo_tcp',
        'tool_spec': {'runtime_site': 'tcp', 'body': runtime['tcp_body']},
        'joint_names': runtime['joint_names'], 'active_names': runtime['joint_names'],
        'positions': dict(zip(runtime['joint_names'], runtime['joints'])), 'locked_joints': {},
        'world': world, 'base_world': runtime['base_world'],
        'current_tool_pose': official_pose(base_inverse @ np.asarray(runtime['tcp_world'])),
        'scene_limits': limits, 'collision_ignores': {}, 'asset_revisions': {},
        'geometry_links': geometry_links, 'shape_keys': shape_keys, 'world_geoms': world_geoms,
        'primitive_spheres': primitive_spheres,
        'collision_policy': runtime['policy'], 'payload_bodies': runtime['payload_bodies'],
        'planning_proxy': runtime.get('planning_proxy'),
        'fixed_simulation_scene': runtime.get('fixed_simulation_scene', False),
        'convex_self': runtime.get('convex_self'),
        'notes': ['Measured runtime geometry and frozen host pair policy; sphere fitting remains approximate.']}
    if live:
        result['live_attachment'] = live
    (directory / 'conversion_manifest.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    return result
