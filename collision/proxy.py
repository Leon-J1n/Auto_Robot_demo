"""Shared sphere/box planning geometry, independent of simulation contacts.

Every merge stays inside one articulated body and one exact source-policy row.
New boxes and grid spheres enclose their source shapes. The sensitive Robotiq
mechanism retains its previously validated cuRobo sphere fit, including that
fit's approximation error, rather than filling its internal gaps with boxes.
"""
from __future__ import annotations

from copy import deepcopy
from collections import OrderedDict
from contextlib import contextmanager
from functools import lru_cache
from hashlib import sha256
from itertools import product
import json
from pathlib import Path

import numpy as np

from collision.backends.simplatform_fcl import CollisionResult
from collision.environment_boxes import FIT_VERSION, fit_environment_boxes


RIGID_PART_CELL_SIZE_M = .025
MAX_GRID_CELLS = 20000

DEFAULTS = dict(sphere_cell_size=.035, container_names=['Tray', 'Basket'], batch_size=32)


@lru_cache
def _arm_profile(model):
    if not model or not model.isascii() or not model.isidentifier():
        return None
    path = Path(__file__).with_name('proxies') / 'arms' / f'{model}.json'
    if not path.is_file():
        return None
    profile = json.loads(path.read_text(encoding='utf-8'))
    required = {'convex_mesh_links', 'mesh_cell_sizes_m'}
    if not isinstance(profile, dict) or not required <= set(profile) <= required | {'convex_self_pairs'}:
        raise ValueError(f'Invalid planning proxy profile for {model}')
    links, sizes = profile['convex_mesh_links'], profile['mesh_cell_sizes_m']
    if (not isinstance(links, list) or any(not isinstance(link, str) or not link for link in links)
            or not isinstance(sizes, dict) or any(
                not isinstance(mesh, str) or not mesh or type(size) not in (int, float)
                or not np.isfinite(size) or size < 1.e-5 for mesh, size in sizes.items())):
        raise ValueError(f'Invalid convex mesh settings in planning proxy profile for {model}')
    pairs = profile.get('convex_self_pairs', [])
    if not isinstance(pairs, list) or any(
            not isinstance(pair, list) or len(pair) != 2 or pair[0] == pair[1]
            or any(not isinstance(link, str) or not link for link in pair) for pair in pairs):
        raise ValueError(f'Invalid convex self pairs in planning proxy profile for {model}')
    return profile


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _geometry_signature(checker):
    """Only immutable local shapes and assembly membership; never contact policy."""
    runtime = checker.backend
    digest = sha256()
    for name in ('geom_pos', 'geom_quat', 'geom_size', 'geom_type', 'geom_bodyid',
                 'geom_dataid', 'mesh_vert', 'mesh_face', 'mesh_vertadr', 'mesh_vertnum',
                 'mesh_faceadr', 'mesh_facenum'):
        values = np.asarray(getattr(runtime.model, name, ()))
        digest.update(name.encode())
        digest.update(str((values.shape, values.dtype)).encode())
        digest.update(values.tobytes())
    for value in (getattr(checker, 'geoms', ()), checker.robot_bodies, getattr(checker, 'body_names', ()),
                  getattr(checker, '_arm_link_names', None), getattr(checker, 'tool_geoms', ()),
                  getattr(checker, 'geom_names', ()),
                  getattr(runtime, 'object_ids', {}),
                  getattr(getattr(getattr(runtime, 'resources', None), 'robot_xml', None), 'attrib', {})):
        digest.update(repr(value).encode())
    return digest.hexdigest()


def _pair_key(a, b):
    return tuple(sorted((tuple(sorted(a['source_geoms'])), tuple(sorted(b['source_geoms'])))))


def _corners(low, high):
    return np.array(list(product(*zip(low, high))), dtype=float)


def _limits(source, geometries):
    ids = [g['id'] for g in geometries]
    index = {v: i for i, v in enumerate(ids)}
    result = np.full((len(ids), len(ids)), float(source['safety_distance']))
    np.fill_diagonal(result, -np.inf)
    for a, b in source['allowed_pairs']:
        if a in index and b in index:
            result[index[a], index[b]] = result[index[b], index[a]] = -np.inf
    for a, b, limit in source['distance_overrides']:
        if a in index and b in index and np.isfinite(result[index[a], index[b]]):
            result[index[a], index[b]] = result[index[b], index[a]] = limit
    # Environment/environment relations never enter the planner. Normalize
    # them before comparing policy rows, so irrelevant IDs cannot prevent merges.
    env = [i for i, g in enumerate(geometries) if not g['robot']]
    result[np.ix_(env, env)] = -np.inf
    return result


def _local_points(g, cache):
    kind, size = g['kind'], np.asarray(g['size'], dtype=float)
    if kind == 'mesh':
        import trimesh
        payload = Path(g['file_path']).read_bytes()
        key = sha256(payload).digest()
        if key in cache:
            return cache[key]
        mesh = trimesh.load(g['file_path'], force='mesh', process=False)
        vertices = np.asarray(mesh.vertices, dtype=float)
        if not len(vertices) or not np.isfinite(vertices).all():
            raise ValueError('Invalid proxy source mesh')
        cache[key] = vertices
        if len(cache) > 512:
            cache.pop(next(iter(cache)))
        return vertices
    if kind == 'box':
        half = size[:3]
    elif kind == 'sphere':
        half = np.full(3, size[0])
    elif kind == 'cylinder':
        half = np.array([size[0], size[0], size[1]])
    elif kind == 'capsule':
        half = np.array([size[0], size[0], size[1] + size[0]])
    elif kind == 'ellipsoid':
        half = size[:3]
    else:
        raise ValueError(f'No conservative planning proxy for geometry {kind!r}')
    return _corners(-half, half)


def _grid_fits(widths, cell):
    counts = np.maximum(1., np.ceil(widths / cell))
    return np.prod(counts) <= MAX_GRID_CELLS


def _cover_box(low, high, cell_size):
    # Each rectangular cell is wholly contained in its circumsphere. Therefore
    # the union covers the entire box, including face interiors, not just vertices.
    lengths = np.maximum(high - low, 1.e-8)
    ratios = lengths / cell_size
    if not _grid_fits(lengths, cell_size):
        raise ValueError('Proxy sphere budget exceeded; author a simpler collider')
    counts = np.maximum(1, np.ceil(ratios).astype(int))
    widths = lengths / counts
    radius = float(np.linalg.norm(widths) / 2)
    axes = [low[i] + (np.arange(counts[i]) + .5) * widths[i] for i in range(3)]
    return [{'center': list(map(float, c)), 'radius': radius} for c in product(*axes)]


def _fit_boundary_cells(centers, half, normals, slack):
    """Circumscribe the part of each grid cell that can intersect the hull."""
    lower, upper = centers - half, centers + half
    for axis, normal in enumerate(normals.T):
        # Moving a coordinate away from the inward corner consumes
        # abs(normal) * distance of slack. Every point of cell ∩ hull
        # lies within these intervals, even at hull edges and tips.
        pos, neg = normal > 1.e-8, normal < -1.e-8
        if pos.any():
            extent = (slack[:, pos] / normal[pos]).min(axis=1)
            upper[:, axis] = np.minimum(upper[:, axis], centers[:, axis] - half[axis] + extent)
        if neg.any():
            extent = (slack[:, neg] / -normal[neg]).min(axis=1)
            lower[:, axis] = np.maximum(lower[:, axis], centers[:, axis] + half[axis] - extent)
    valid = (lower <= upper).all(axis=1)
    lower, upper = lower[valid], upper[valid]
    return (lower + upper) / 2, np.linalg.norm(upper - lower, axis=1) / 2


def _cover_convex_mesh(geom, cell_size, cache, *, clip_cells=False):
    """Cover a convex mesh with conservative spheres in its local frame."""
    from scipy.spatial import ConvexHull, QhullError

    points = _local_points(geom, cache)
    key = ('convex-cover', sha256(points.tobytes()).digest(), float(cell_size), clip_cells)
    cached = cache.get(key)
    if cached is None:
        low, high = points.min(axis=0), points.max(axis=0)
        cells = _cover_box(low, high, cell_size)
        try:
            planes = ConvexHull(points).equations
        except QhullError:
            # Flat or collinear source meshes still have a conservative local box.
            planes = np.column_stack((np.vstack((np.eye(3), -np.eye(3))), np.r_[-high, low]))
        normals = planes[:, :3]
        plane_limits = -planes[:, 3] + 1.e-8
        widths = np.maximum(high - low, 1.e-8)
        half = widths / np.maximum(1, np.ceil(widths / cell_size)) / 2
        centers = np.asarray([sphere['center'] for sphere in cells])
        reach = np.abs(normals) @ half
        fitted = []
        # Bound the temporary cell-by-plane arrays for high-resolution meshes.
        batch_size = max(1, 262144 // len(normals))
        for first in range(0, len(centers), batch_size):
            block = centers[first:first + batch_size]
            # Slack from the most inward corner of each cell to each hull plane.
            slack = (plane_limits + reach) - block @ normals.T
            keep = (slack >= 0).all(axis=1)
            block, slack = block[keep], slack[keep]
            if clip_cells:
                block, radii = _fit_boundary_cells(block, half, normals, slack)
            else:
                radii = np.full(len(block), cells[0]['radius'])
            fitted.append(np.column_stack((block, radii)))
        cached = np.concatenate(fitted)
        cache[key] = cached
        if len(cache) > 512:
            cache.pop(next(iter(cache)))
    transform = np.asarray(geom['matrix'])
    centers = cached[:, :3] @ transform[:3, :3].T + transform[:3, 3]
    return [dict(center=center.tolist(), radius=float(radius)) for center, radius in zip(centers, cached[:, 3])]


def _cover_rigid_primitive(geom, cell):
    """Fit a local box, ellipsoid or cylinder, then transform its balls to the link."""
    size = np.asarray(geom['size'])
    kind = geom['kind']
    half = np.array([size[0], size[0], size[1]]) if kind == 'cylinder' else size
    cells = _cover_box(-half, half, cell)
    centers = np.array([s['center'] for s in cells])
    radii = np.full(len(cells), cells[0]['radius'])
    if kind != 'box' and np.all(half > 0):
        # In normalized coordinates each curved cross section is a unit ball.
        # The nearest point of the cell gives both a rejection test and a bound
        # on each coordinate when all other coordinates are as close as possible.
        dims = 2 if kind == 'cylinder' else 3
        widths = np.maximum(2 * half, 1.e-8)
        steps = widths / np.ceil(widths / cell) / 2
        lower, upper = centers - steps, centers + steps
        nearest = np.maximum(np.abs(centers[:, :dims]) - steps[:dims], 0) / half[:dims]
        squares = nearest ** 2
        slack = 1. + 1.e-12 - squares.sum(axis=1)
        keep = slack >= 0
        bound = half[:dims] * np.sqrt(slack[keep, None] + squares[keep])
        lower, upper = lower[keep], upper[keep]
        lower[:, :dims] = np.maximum(lower[:, :dims], -bound)
        upper[:, :dims] = np.minimum(upper[:, :dims], bound)
        centers = (lower + upper) / 2
        radii = np.linalg.norm(upper - lower, axis=1) / 2
    transform = np.asarray(geom['matrix'])
    centers = centers @ transform[:3, :3].T + transform[:3, 3]
    return [dict(center=c.tolist(), radius=float(r)) for c, r in zip(centers, radii)]


def _cover_axial(geom, cell, *, exact_caps=False):
    radius, half = geom['size'][:2]
    count = max(1, int(np.ceil(2 * half / cell)))
    axial = -half + (np.arange(count) + .5) * 2 * half / count
    if geom['kind'] == 'capsule':
        axial = np.r_[-half, axial, half]
    radii = np.full(len(axial), np.hypot(radius, half / count))
    if exact_caps and geom['kind'] == 'capsule':
        radii[[0, -1]] = radius
    transform = np.asarray(geom['matrix'])
    centers = axial[:, None] * transform[:3, 2] + transform[:3, 3]
    return [dict(center=c.tolist(), radius=float(r)) for c, r in zip(centers, radii)]


def _cover_rigid_part(geom, cell, cache, *, mesh_cell_limit=None):
    kind = geom['kind']
    if kind == 'sphere':
        return [dict(center=np.asarray(geom['matrix'])[:3, 3].tolist(), radius=float(geom['size'][0]))]
    refined = min(cell, RIGID_PART_CELL_SIZE_M, mesh_cell_limit or cell)
    if kind in ('capsule', 'cylinder'):
        radius, half = geom['size'][:2]
        if kind == 'capsule' or radius <= refined or not _grid_fits(2 * np.array([radius, radius, half]), refined):
            return _cover_axial(geom, refined, exact_caps=True)
        return _cover_rigid_primitive(geom, refined)
    widths = np.ptp(_local_points(geom, cache), axis=0)
    # Avoid making a previously supported part exceed the grid allocation limit.
    fit_cell = refined if _grid_fits(widths, refined) else cell
    if kind == 'mesh':
        return _cover_convex_mesh(geom, fit_cell, cache, clip_cells=True)
    return _cover_rigid_primitive(geom, fit_cell)


def _gripper_spheres(g, templates, point_cache=None):
    shape = {key:g[key] for key in ('kind', 'size')}
    if 'file_path' in g:
        shape['mesh_sha256'] = sha256(Path(g['file_path']).read_bytes()).hexdigest()
    template = templates.get(_digest(shape))
    if template is None or template['shape'] != shape:
        # Source convex parts can change after importer/decomposition updates.
        # A conservative cover remains valid for broadphase; all overlapping
        # candidates are checked against source geometry in _evaluate.
        points = _local_points(g, {} if point_cache is None else point_cache)
        spheres = _cover_box(points.min(axis=0), points.max(axis=0), DEFAULTS['sphere_cell_size'])
        transform = np.asarray(g['matrix'])
        return [dict(center=(transform[:3, :3] @ s['center'] + transform[:3, 3]).tolist(), radius=s['radius'])
                for s in spheres]
    transform = np.asarray(g['matrix'])
    return [dict(center=(transform[:3,:3] @ s['center'] + transform[:3,3]).tolist(), radius=float(s['radius']))
            for s in template['spheres']]


def _convex_self_model(pairs, source, proxies, cache, payload_bodies):
    from scipy.spatial import ConvexHull

    names = {name for pair in pairs for name in pair}
    by_id = {geom['id']: geom for geom in source}
    shapes = []
    for proxy in proxies:
        if (not proxy['robot'] or proxy['body_name'] not in names
                or proxy['body'] in payload_bodies or len(proxy['source_geoms']) != 1):
            continue
        geom = by_id[proxy['source_geoms'][0]]
        if geom['kind'] != 'mesh':
            continue
        points = _local_points(geom, cache)
        hull = ConvexHull(points)
        pose = np.asarray(geom['matrix'])
        normals = np.unique(hull.equations[:, :3].round(6), axis=0) @ pose[:3, :3].T
        vertices = points[hull.vertices] @ pose[:3, :3].T + pose[:3, 3]
        shapes.append(dict(id=proxy['id'], body=proxy['body'], name=proxy['body_name'],
                           vertices=vertices.tolist(), normals=normals.tolist()))
    return dict(pairs=pairs, shapes=shapes)


def _source_groups(geoms, arm_bodies, limits):
    groups = {}
    for i, g in enumerate(geoms):
        # Keep convex arm parts separate: a shared box around several pieces
        # fills joints/cavities and creates excessive covering spheres.
        individual = g['body'] in arm_bodies or g['kind'] in ('cylinder', 'capsule', 'sphere', 'mesh')
        primitive = g['id'] if g['robot'] and individual else None
        key = (g['body'], g['robot'], limits[i].tobytes(), primitive)
        groups.setdefault(key, []).append(i)
    return groups


def _project_snapshot(raw, output, report, limits, lift_bounds=None):
    """Map the current source collision rules to the fitted shapes, in proxy ID order."""
    policy = dict(raw['policy'], source_fingerprint=raw['policy']['fingerprint'])
    source_index = {g['id']: i for i, g in enumerate(raw['geometries'])}
    representative = np.array([source_index[g['source_geoms'][0]] for g in output])
    robot = np.array([g['robot'] for g in output], dtype=bool)
    a, b = np.triu_indices(len(output), 1)
    active = robot[a] | robot[b]
    a, b = a[active], b[active]
    values = limits[representative[a], representative[b]]
    if lift_bounds:
        base = {tuple(sorted((i, j))): value for i, j, value in raw['policy'].get('base_distance_overrides', [])}
        for n, (i, j) in enumerate(zip(a, b)):
            bound = lift_bounds.get(_pair_key(output[i], output[j]))
            if bound is not None and np.isfinite(values[n]):
                pair = tuple(sorted((output[i]['source_geoms'][0], output[j]['source_geoms'][0])))
                values[n] = min(base.get(pair, policy['safety_distance']), bound)
    allowed = ~np.isfinite(values)
    override = ~allowed & (values != policy['safety_distance'])
    policy['allowed_pairs'] = np.column_stack((a[allowed], b[allowed])).tolist()
    policy['distance_overrides'] = [list(row) for row in zip(a[override].tolist(), b[override].tolist(),
                                                             values[override].tolist())]

    # A proxy pair is an arm/environment pair only if every underlying pair is.
    geom_to_proxy = {g: i for i, shape in enumerate(output) for g in shape['source_geoms']}
    counts = {}
    for x, y in set(tuple(sorted(pair)) for pair in raw['policy'].get('arm_environment_pairs', ())):
        i, j = geom_to_proxy.get(x), geom_to_proxy.get(y)
        if i is None or j is None or i == j or not (robot[i] or robot[j]):
            continue
        pair = (min(i, j), max(i, j))
        counts[pair] = counts.get(pair, 0) + 1
    policy['arm_environment_pairs'] = [[i, j] for (i, j), count in sorted(counts.items())
                                       if count == len(output[i]['source_geoms']) * len(output[j]['source_geoms'])]
    policy['fingerprint'] = _digest([policy, output, report])
    return {**raw, 'geometries': output, 'policy': policy, 'planning_proxy': report}


def _validate_source_geometry(raw):
    geoms = raw['geometries']
    if not any(g['robot'] for g in geoms):
        raise ValueError('Planning proxy requires robot geometry')
    bodies = {g['body'] for g in geoms}
    transforms = np.asarray([g['matrix'] for g in geoms] + [raw['body_world'][str(b)] for b in bodies], dtype=float)
    if (transforms.shape[1:] != (4, 4) or not np.isfinite(transforms).all()
            or not np.allclose(transforms[:, 3], [0, 0, 0, 1], atol=1.e-8)):
        raise ValueError('Planning proxy requires finite rigid transforms')
    rotations = transforms[:, :3, :3]
    if not np.allclose(rotations.transpose(0, 2, 1) @ rotations, np.eye(3), atol=1.e-7):
        raise ValueError('Planning proxy requires finite rigid transforms')
    sizes = np.asarray([g['size'] for g in geoms], dtype=float)
    if sizes.shape != (len(geoms), 3) or not np.isfinite(sizes).all() or np.any(sizes < 0):
        raise ValueError('Invalid source proxy dimensions')


def simplify_snapshot(raw: dict, options=None, *, point_cache=None, lift_bounds=None, geometry_template=None,
                      model_geometry_key=None) -> dict:
    if options and set(options) - set(DEFAULTS):
        raise ValueError(f'Unknown planning proxy options: {sorted(set(options)-set(DEFAULTS))}')
    options = {**deepcopy(DEFAULTS), **deepcopy(options or {})}
    cell = float(options['sphere_cell_size'])
    if isinstance(options['sphere_cell_size'], bool) or not np.isfinite(cell) or cell < 1.e-5:
        raise ValueError('sphere_cell_size must be positive and finite')
    if not isinstance(options['container_names'], list) or any(not isinstance(name,str) or not name for name in options['container_names']):
        raise ValueError('container_names must contain object names')
    if isinstance(options['batch_size'], bool) or not isinstance(options['batch_size'],int) or not 1 <= options['batch_size'] <= 256:
        raise ValueError('Proxy batch_size must be an integer in [1, 256]')
    geoms = raw['geometries']
    _validate_source_geometry(raw)
    point_cache = {} if point_cache is None else point_cache
    arm_model = raw.get('arm_model')
    profile = _arm_profile(arm_model)
    mesh_links = set(profile['convex_mesh_links']) if profile is not None else set()
    mesh_sizes = profile['mesh_cell_sizes_m'] if profile is not None else {}
    payload_bodies = set(raw.get('payload_bodies', ()))
    # Older snapshots only identify the arm meshes explicitly listed in a profile.
    legacy_arm_membership = 'arm_bodies' not in raw
    arm_bodies = set(raw.get('arm_bodies', ())) - payload_bodies
    templates = json.loads((Path(__file__).with_name('proxies') / 'robotiq_2f85.json').read_text())['templates']
    limits = _limits(raw['policy'], geoms)
    groups = _source_groups(geoms, arm_bodies, limits)
    reused_geometry = False
    output = None
    if (geometry_template is not None
            and geometry_template.get('planning_proxy', {}).get('environment_box_fit') == FIT_VERSION
            and geometry_template['planning_proxy'].get('options') == options
            and raw.get('arm_bodies') == geometry_template.get('arm_bodies')
            and raw.get('payload_bodies') == geometry_template.get('payload_bodies')):
        by_id = {g['id']: i for i, g in enumerate(geoms)}
        candidate = geometry_template['geometries']
        valid = sorted(x for g in candidate for x in g['source_geoms']) == sorted(by_id)
        for group in candidate:
            indices = [by_id[x] for x in group['source_geoms']] if valid else []
            if indices and any(not np.array_equal(limits[indices[0]], limits[i]) for i in indices[1:]):
                valid = False
        if valid:
            reused_geometry = True
            output = [dict(item) for item in candidate]
            for group in output:
                if not group['robot']:
                    group['matrix'] = (np.asarray(raw['body_world'][str(group['body'])]) @
                                       np.asarray(group['local_matrix'])).tolist()
    if output is None:
        output = []
        for (_, robot, _, _), members in groups.items():
            first = geoms[members[0]]
            body_world = np.asarray(raw['body_world'][str(first['body'])], dtype=float)
            # Cache body-local covers independently of policy and payload membership.
            # A policy split changes member IDs and therefore cannot reuse a merged cover.
            is_arm = robot and first['body'] in arm_bodies
            if model_geometry_key is not None:
                cover_key = ('model-cover', model_geometry_key, robot, is_arm, first['body'] in payload_bodies,
                             tuple(geoms[i]['id'] for i in members))
            else:
                shapes = []
                for i in members:
                    geom = geoms[i]
                    local = np.asarray(geom['matrix'])
                    if not robot:
                        local = np.linalg.inv(body_world) @ local
                    shape = {k: v for k, v in geom.items() if k != 'matrix'}
                    shape['matrix'] = local.tolist()
                    if 'file_path' in geom:
                        shape['mesh_sha256'] = sha256(Path(geom['file_path']).read_bytes()).hexdigest()
                    shapes.append(shape)
                cover_key = ('body-cover', _digest([shapes, options, arm_model, legacy_arm_membership,
                                                    is_arm, first['body'] in payload_bodies]))
            cached_cover = point_cache.get(cover_key)
            if cached_cover is not None:
                for cached in cached_cover:
                    item = dict(cached)
                    item['id'] = len(output)
                    item['name'] = f"proxy_{len(output)}"
                    if not robot:
                        item['matrix'] = (body_world @ np.asarray(item['local_matrix'])).tolist()
                    output.append(item)
                continue
            cover_start = len(output)
            parts = []
            for i in members:
                geom = geoms[i]
                transform = np.asarray(geom['matrix'], dtype=float)
                if not robot:
                    transform = np.linalg.solve(body_world, transform)
                parts.append(_local_points(geom, point_cache) @ transform[:3, :3].T + transform[:3, 3])
            if robot:
                fitted = [(range(len(members)), None, None)]
            else:
                fitted = fit_environment_boxes(parts, open_container=first['body_name'] in options['container_names'])
            for selection, local, half_size in fitted:
                selected = [members[j] for j in selection]
                item = dict(id=len(output), body=first['body'], robot=robot,
                            name=f'proxy_{len(output)}', body_name=first['body_name'],
                            source_geoms=[int(geoms[j]['id']) for j in selected])
                if robot:
                    if first['body_name'].startswith('robotiq_2f85') and first['body_name'].endswith('_pad'):
                        spheres = [s for j in selected for s in
                                   (_cover_convex_mesh(geoms[j], min(cell, .012), point_cache)
                                    if geoms[j]['kind'] == 'mesh' else _gripper_spheres(geoms[j], templates, point_cache))]
                    elif first['body_name'].startswith('robotiq_2f85'):
                        spheres = [s for j in selected for s in _gripper_spheres(geoms[j], templates, point_cache)]
                    elif first['body'] in payload_bodies:
                        # Fit each convex part in its own frame. Rotating a mesh into
                        # a body-aligned box first unnecessarily fills exterior space.
                        spheres = [sphere for j in selected for sphere in
                                   _cover_rigid_part(geoms[j], cell, point_cache)]
                    elif is_arm:
                        spheres = _cover_rigid_part(first, cell, point_cache, mesh_cell_limit=mesh_sizes.get(first['name']))
                    elif (legacy_arm_membership and len(selected) == 1 and first['kind'] == 'mesh'
                          and first['body'] not in payload_bodies
                          and (first['body_name'] in mesh_links or first['name'] in mesh_sizes)):
                        mesh_cell = min(cell, mesh_sizes.get(first['name'], cell))
                        spheres = _cover_convex_mesh(first, mesh_cell, point_cache, clip_cells=True)
                    elif len(selected) == 1 and first['kind'] == 'sphere':
                        transform = np.asarray(first['matrix'])
                        spheres = [dict(center=transform[:3, 3].tolist(), radius=float(first['size'][0]))]
                    elif len(selected) == 1 and first['kind'] in ('cylinder', 'capsule'):
                        spheres = _cover_axial(first, cell)
                    else:
                        points = np.concatenate(parts)
                        spheres = _cover_box(points.min(axis=0), points.max(axis=0), cell)
                    item.update(kind='sphere_set', size=[0., 0., 0.], matrix=np.eye(4).tolist(), spheres=spheres)
                else:
                    item.update(kind='box', size=half_size.tolist(),
                                local_matrix=local.tolist(), matrix=(body_world @ local).tolist())
                output.append(item)
            point_cache[cover_key] = [dict(item) for item in output[cover_start:]]
            if len(point_cache) > 2048:
                point_cache.pop(next(iter(point_cache)))
    report = dict(schema_version=1, geometry_source='source_convex_geometry',
                  source_geometry_count=len(geoms), proxy_geometry_count=len(output),
                  environment_box_fit=FIT_VERSION,
                  robot_spheres=sum(len(g.get('spheres', [])) for g in output),
                  world_boxes=sum(not g['robot'] for g in output), options=options,
                  arm_model=arm_model, arm_profile=arm_model if profile is not None else None,
                  coverage='outer_envelope_except_retained_gripper_sphere_fit',
                  gripper_fit='retained_validated_cuRobo_voxel_templates',
                  maximum_box_cover_extra_m=float(np.sqrt(3) * cell / 2))
    result = _project_snapshot(raw, output, report, limits, lift_bounds)
    if reused_geometry and 'convex_self' in geometry_template:
        result['convex_self'] = deepcopy(geometry_template['convex_self'])
    elif profile and profile.get('convex_self_pairs'):
        result['convex_self'] = _convex_self_model(profile['convex_self_pairs'], geoms, output,
                                                  point_cache, payload_bodies)
    return result


class PlanningProxy:
    """CPU batch queries and cuRobo export over the exact same proxy parameters."""

    _COMPILED_FIELDS = ('snapshot', 'spheres', 'sphere_bodies', 'sphere_geoms',
        'sphere_groups', 'group_counts', 'group_starts', 'group_radii',
        'self_pairs', 'self_pair_groups', 'self_group_limits', 'world_pairs',
        'world_pair_groups', 'world_group_limits', 'world_half', 'source_geometries', 'source_limits',
        '_base_proxy_policy', '_lift_base_limits', '_applied_lift_bounds', '_geometry_key')

    def __init__(self, checker, options=None):
        self.checker = checker
        self.options = {**deepcopy(DEFAULTS), **deepcopy(options or {})}
        self._key = None
        self._paths = OrderedDict()
        self._data = None
        self._point_cache = {}
        self._layouts = OrderedDict()
        self.lift_bounds = {}
        self._scope_state = None
        self._structure_key = None
        self._compiled = OrderedDict()
        self._geometry_key = None
        self.stats = dict(builds=0, structure_hits=0, state_refreshes=0, configurations=0, path_queries=0, path_hits=0)

    def for_preview(self, checker):
        """Seed an isolated preview with read-only fitted shapes from the same model."""
        preview = PlanningProxy(checker, self.options)
        preview._layouts = self._layouts.copy()
        preview._point_cache = self._point_cache.copy()
        return preview

    def _geometry_snapshot(self, raw, geometry_key, limits):
        geoms = raw['geometries']
        arm = set(raw.get('arm_bodies', ())) - set(raw.get('payload_bodies', ()))
        groups = _source_groups(geoms, arm, limits)
        # A policy change can split or merge a body. Require the same ordered
        # partition, robot/world membership and attachment before reusing a fit.
        partition = tuple((robot, tuple(geoms[i]['id'] for i in members))
                          for (_, robot, _, _), members in groups.items())
        layout_key = (geometry_key, tuple(raw.get('arm_bodies', ())), tuple(raw.get('payload_bodies', ())), partition)
        layout = None
        if (self._geometry_key == geometry_key and self.snapshot.get('arm_bodies') == raw.get('arm_bodies')
                and self.snapshot.get('payload_bodies') == raw.get('payload_bodies')):
            # Preserve the active fit when a relaxed policy would permit a coarser box.
            # Refitting that box could fill a previously traversable gap.
            group_for = {ident: group for group, (_, ids) in enumerate(partition) for ident in ids}
            if all(all(group_for[g] == group_for[shape['source_geoms'][0]] for g in shape['source_geoms'])
                   for shape in self.snapshot['geometries']):
                layout = self.snapshot
        if layout is None and layout_key in self._layouts:
            layout = self._layouts[layout_key]
            self._layouts.move_to_end(layout_key)
        if layout is None:
            snapshot = simplify_snapshot(raw, self.options, point_cache=self._point_cache,
                                         model_geometry_key=geometry_key)
            self._layouts[layout_key] = {k: snapshot[k] for k in ('geometries', 'planning_proxy', 'convex_self')
                                         if k in snapshot}
            if len(self._layouts) > 4:
                self._layouts.popitem(last=False)
            return snapshot
        _validate_source_geometry(raw)
        shapes = []
        for group in layout['geometries']:
            if not group['robot']:
                world_pose = np.asarray(raw['body_world'][str(group['body'])]) @ group['local_matrix']
                group = dict(group, matrix=world_pose.tolist())
            shapes.append(group)
        snapshot = _project_snapshot(raw, shapes, layout['planning_proxy'], limits)
        if 'convex_self' in layout:
            snapshot['convex_self'] = layout['convex_self']
        return snapshot

    def prepare(self, constraints, *, allowed_geom_ids=None, gripper_width=None, need_cpu_pairs=True):
        from collision.planning_policy import planning_signature
        from libraries.curobo.runtime_policy import export_runtime
        checker = self.checker
        state = self._scope_state or planning_signature(checker.backend, checker)
        key = (state, _digest(self.options), repr(self.lift_bounds),
               float(constraints.get('safety_distance', 0.)), constraints.get('avoid_collision', True),
               tuple(sorted(map(str, allowed_geom_ids or ()))), gripper_width)
        if key != self._key:
            self._paths.clear()
            self._key = None
            # Proxy-measured gaps change thresholds only. Source pair rules,
            # geometry and attachment identity remain in this signature.
            structure_key = (planning_signature(checker.backend, checker,
                include_state=False, include_proxy_bounds=False), key[1], *key[3:])
            if structure_key != self._structure_key and structure_key in self._compiled:
                for name, value in self._compiled[structure_key].items():
                    setattr(self, name, value)
                self._structure_key = structure_key
                self._compiled.move_to_end(structure_key)
                self.stats['structure_hits'] += 1
            if structure_key == self._structure_key:
                snapshot = export_runtime(checker.backend, checker, constraints, _raw=True,
                    gripper_width=gripper_width, allowed_geom_ids=allowed_geom_ids,
                    _template=self.snapshot)
                # Geometry/source rules are unchanged. Refresh transforms and
                # apply current proxy clearance bounds without rebuilding shapes.
                snapshot['policy'] = self._policy_for_lift_bounds()
                snapshot['policy']['scene_revision'] = int(getattr(checker, 'scene_revision', 0))
                snapshot['policy']['fingerprint'] = _digest([
                    snapshot['policy']['fingerprint'], snapshot['policy']['scene_revision'],
                    snapshot['state_signature']])
                self.snapshot = snapshot
                self.geometries = snapshot['geometries']
                self.robots = [g for g in self.geometries if g['robot']]
                self.world = [g for g in self.geometries if not g['robot']]
                self.world_centers = np.array([np.asarray(g['matrix'])[:3, 3] for g in self.world]).reshape(-1, 3)
                self.world_rotations = np.array([np.asarray(g['matrix'])[:3, :3] for g in self.world]).reshape(-1, 3, 3)
                if self.self_pairs is not None and self._applied_lift_bounds != self.lift_bounds:
                    self._compile_pair_limits(thresholds_only=True)
                self._key = key
                self.stats['state_refreshes'] += 1
                if need_cpu_pairs:
                    self._ensure_cpu_pairs()
                return self.snapshot
            geometry_key = (_geometry_signature(checker), key[1])
            same_model = geometry_key == self._geometry_key
            raw = export_runtime(checker.backend, checker, constraints, _raw=True,
                                 gripper_width=gripper_width, allowed_geom_ids=allowed_geom_ids,
                                 _source_template=list(self.source_geometries.values()) if same_model else None)
            source_limits = _limits(raw['policy'], raw['geometries'])
            snapshot = self._geometry_snapshot(raw, geometry_key, source_limits)
            self._geometry_key = geometry_key
            self._base_proxy_policy = dict(snapshot['policy'])
            base_overrides = {tuple(sorted((a, b))): value
                              for a, b, value in raw['policy'].get('base_distance_overrides', [])}
            self._lift_base_limits = {
                _pair_key(a, b): (a['id'], b['id'], base_overrides.get(
                    tuple(sorted((a['source_geoms'][0], b['source_geoms'][0]))), raw['policy']['safety_distance']))
                for i, a in enumerate(snapshot['geometries']) for b in snapshot['geometries'][i + 1:]
                if a['robot'] or b['robot']}
            snapshot['policy'] = self._policy_for_lift_bounds()
            self.source_geometries = {g['id']: g for g in raw['geometries']}
            self.source_limits = {(a['id'], b['id']): source_limits[i, j]
                                  for i, a in enumerate(raw['geometries'])
                                  for j, b in enumerate(raw['geometries'])
                                  if a['robot'] or b['robot']}
            self.snapshot = snapshot
            self.geometries = snapshot['geometries']
            self.robots = [g for g in self.geometries if g['robot']]
            self.world = [g for g in self.geometries if not g['robot']]
            self.spheres = np.array([[*s['center'], s['radius']] for g in self.robots for s in g['spheres']])
            self.sphere_bodies = np.array([g['body'] for g in self.robots for s in g['spheres']], dtype=int)
            self.sphere_geoms = np.array([g['id'] for g in self.robots for s in g['spheres']], dtype=int)
            self.sphere_groups = np.repeat(np.arange(len(self.robots)), [len(g['spheres']) for g in self.robots])
            self.group_counts = np.array([len(g['spheres']) for g in self.robots])
            self.group_starts = np.r_[0, np.cumsum(self.group_counts)[:-1]]
            group_radii = []
            for group in self.robots:
                local = np.array([s['center'] for s in group['spheres']])
                radii = np.array([s['radius'] for s in group['spheres']])
                group_radii.append(np.max(np.linalg.norm(local-local.mean(axis=0),axis=1)+radii))
            self.group_radii = np.array(group_radii)
            # GPU validation uses its own pair arrays. Materialize the large
            # CPU sphere-pair tables only when a host collision query needs them.
            self.self_pairs = self.self_pair_groups = self.self_group_limits = None
            self.world_pairs = self.world_pair_groups = self.world_group_limits = None
            self._applied_lift_bounds = None
            self.world_centers = np.array([np.asarray(g['matrix'])[:3, 3] for g in self.world]).reshape(-1, 3)
            self.world_rotations = np.array([np.asarray(g['matrix'])[:3, :3] for g in self.world]).reshape(-1, 3, 3)
            self.world_half = np.array([g['size'] for g in self.world]).reshape(-1, 3)
            self._key = key
            self._structure_key = structure_key
            self._compiled[structure_key] = {name: getattr(self, name) for name in self._COMPILED_FIELDS}
            self._compiled.move_to_end(structure_key)
            while len(self._compiled) > 4:
                self._compiled.popitem(last=False)
            self.stats['builds'] += 1
        if need_cpu_pairs:
            self._ensure_cpu_pairs()
        return self.snapshot

    def _ensure_cpu_pairs(self):
        if self.self_pairs is None:
            self._compile_pair_limits()
            saved = self._compiled[self._structure_key]
            for name in ('self_pairs', 'self_pair_groups', 'self_group_limits', 'world_pairs',
                         'world_pair_groups', 'world_group_limits', '_applied_lift_bounds'):
                saved[name] = getattr(self, name)

    def _policy_for_lift_bounds(self):
        # Immutable source pair lists can be shared internally. Only thresholds,
        # fingerprints and revision metadata change; public exports are deep copies.
        policy = dict(self._base_proxy_policy)
        # Start from the unmodified policy on every update, including scope exit.
        overrides = {tuple(sorted((a, b))): value for a, b, value in policy['distance_overrides']}
        allowed = {tuple(sorted(pair)) for pair in policy['allowed_pairs']}
        for key, bound in self.lift_bounds.items():
            entry = self._lift_base_limits.get(key)
            if entry is None:
                continue
            first, second, base_limit = entry
            pair = tuple(sorted((first, second)))
            if pair in allowed:
                continue
            limit = min(base_limit, bound)
            if limit == policy['safety_distance']:
                overrides.pop(pair, None)
            else:
                overrides[pair] = float(limit)
        policy['distance_overrides'] = [[a, b, limit] for (a, b), limit in sorted(overrides.items())]
        policy['fingerprint'] = _digest([self._base_proxy_policy['fingerprint'], policy['distance_overrides']])
        return policy

    def _compile_pair_limits(self, *, thresholds_only=False):
        limits = _limits(self.snapshot['policy'], self.geometries)
        if thresholds_only:
            # Lift bounds modify finite distances, never the allowed-pair topology.
            aa, bb, _ = self.self_pairs
            self.self_pairs = aa, bb, limits[self.sphere_geoms[aa], self.sphere_geoms[bb]]
            aa, bb, _ = self.world_pairs
            world_ids = np.array([g['id'] for g in self.world], dtype=int)
            self.world_pairs = aa, bb, limits[self.sphere_geoms[aa], world_ids[bb]]
            group_ids = np.array([g['id'] for g in self.robots], dtype=int)
            self.self_group_limits = limits[np.ix_(group_ids, group_ids)]
            self.world_group_limits = limits[np.ix_(group_ids, world_ids)]
            self._applied_lift_bounds = dict(self.lift_bounds)
            return
        aa, bb = np.triu_indices(len(self.spheres), 1)
        values = limits[self.sphere_geoms[aa], self.sphere_geoms[bb]]
        keep = np.isfinite(values)
        self.self_pairs = aa[keep], bb[keep], values[keep]
        self.self_pair_groups = self.sphere_groups[aa[keep]] * len(self.robots) + self.sphere_groups[bb[keep]]
        group_ids = np.array([g['id'] for g in self.robots], dtype=int)
        self.self_group_limits = limits[np.ix_(group_ids, group_ids)]
        aa, bb = np.indices((len(self.spheres), len(self.world))).reshape(2, -1)
        world_ids = np.array([g['id'] for g in self.world], dtype=int)
        values = limits[self.sphere_geoms[aa], world_ids[bb]]
        keep = np.isfinite(values)
        self.world_pairs = aa[keep], bb[keep], values[keep]
        self.world_pair_groups = self.sphere_groups[aa[keep]] * len(self.world) + bb[keep]
        self.world_group_limits = limits[np.ix_(group_ids, world_ids)]
        self._applied_lift_bounds = dict(self.lift_bounds)

    def export_runtime(self, constraints):
        return deepcopy(self.prepare(constraints))

    @contextmanager
    def query_scope(self):
        """One exact before/after state guard for a synchronous plan."""
        from collision.planning_policy import planning_signature
        if self._scope_state is not None:
            yield
            return
        before = planning_signature(self.checker.backend, self.checker)
        self._scope_state = before
        try:
            yield
        finally:
            self._scope_state = None
            if before != planning_signature(self.checker.backend, self.checker):
                self._paths.clear()
                raise RuntimeError('Scene or policy changed during proxy collision validation')

    def check_gripper_world(self, data, delta, environment_ids, safety_distance):
        """Test the GPU gripper spheres at a proposed TCP against eligible world boxes."""
        snapshot = self.prepare(dict(safety_distance=safety_distance), need_cpu_pairs=False)
        world = [i for i, box in enumerate(self.world)
                 if not environment_ids.isdisjoint(box['source_geoms'])]
        groups = [group['id'] for group in self.robots
                  if not self.checker.tool_geoms.isdisjoint(group['source_geoms'])]
        indices = np.flatnonzero(np.isin(self.sphere_geoms, groups))
        if not len(indices) or not world:
            return CollisionResult(False, float('inf'), ())
        bodies = self.sphere_bodies[indices]
        centers = (np.einsum('nij,nj->ni', data.xmat[bodies].reshape(-1, 3, 3), self.spheres[indices, :3])
                   + data.xpos[bodies])
        centers = centers @ delta[:3, :3].T + delta[:3, 3]
        local = np.einsum('swi,wij->swj', centers[:, None] - self.world_centers[world],
                          self.world_rotations[world])
        q = np.abs(local) - self.world_half[world]
        gaps = np.linalg.norm(np.maximum(q, 0), axis=2) + np.minimum(q.max(axis=2), 0)
        gaps -= self.spheres[indices, 3, None]
        limits = _limits(snapshot['policy'], self.geometries)
        box_ids = [self.world[i]['id'] for i in world]
        pair_limits = limits[np.ix_(self.sphere_geoms[indices], box_ids)]
        deficit = pair_limits - gaps
        sphere, box = np.unravel_index(np.argmax(deficit), gaps.shape)
        minimum = float(np.min(gaps, where=np.isfinite(pair_limits), initial=np.inf))
        if deficit[sphere, box] <= 1.e-7:
            return CollisionResult(False, minimum, ())
        gap = float(gaps[sphere, box])
        return CollisionResult(True, gap, ({
            'geom1': self.geometries[self.sphere_geoms[indices[sphere]]]['body_name'],
            'geom2': self.world[world[box]]['body_name'], 'distance': gap,
            'geometry_source': 'planning_proxy', 'self_collision': False},))

    def _lift_box_gap(self, centers, radii, world_index):
        local = (centers - self.world_centers[world_index]) @ self.world_rotations[world_index]
        q = np.abs(local) - self.world_half[world_index]
        gaps = np.linalg.norm(np.maximum(q, 0), axis=1) + np.minimum(q.max(axis=1), 0)
        return float(np.min(gaps - radii))

    def capture_lift_clearance(self, safety_distance, moving_geoms):
        """Measure both source-selected and independently tight proxy pairs at lift entry."""
        self.lift_bounds.clear()
        self._key = None
        self.prepare(dict(safety_distance=safety_distance), need_cpu_pairs=False)
        centers = self._centers([self.checker.backend.get_joint_positions()], None)[0]
        source = self.checker._lift_clearance_pairs
        allowed = {tuple(pair) for pair in self._base_proxy_policy['allowed_pairs']}
        for robot in self.robots:
            if moving_geoms.isdisjoint(robot['source_geoms']):
                continue
            indices = np.flatnonzero(self.sphere_geoms == robot['id'])
            for j, world in enumerate(self.world):
                if tuple(sorted((robot['id'], world['id']))) in allowed:
                    continue
                key = _pair_key(robot, world)
                normal_limit = self._lift_base_limits[key][2]
                gap = self._lift_box_gap(centers[indices], self.spheres[indices, 3], j)
                if gap > max(0., normal_limit) and not any(
                        frozenset((a, b)) in source for a in robot['source_geoms'] for b in world['source_geoms']):
                    continue
                lower = gap - 1.e-6 if gap < 0 else max(0., gap - 1.e-6)
                self.lift_bounds[key] = lower
        self._key = None

    def _centers(self, configurations, gripper_width):
        import mujoco
        from scipy.spatial.transform import Rotation
        checker, runtime = self.checker, self.checker.backend
        model = runtime.model
        if self._data is None:
            self._data = mujoco.MjData(model)
        data = self._data
        data.qpos[:] = runtime.data.qpos
        data.mocap_pos[:] = runtime.data.mocap_pos
        data.mocap_quat[:] = runtime.data.mocap_quat
        if gripper_width is not None:
            from demo.interaction.table_clearance import set_static_gripper_width
            set_static_gripper_width(model, data, gripper_width, runtime.gripper_controller.maximum_width)
        controller = runtime.gripper_controller
        held = getattr(controller, 'held_name', None)
        payload = runtime.object_ids.get(held) if held else None
        free = payload is not None and model.body_jntnum[payload] and model.jnt_type[model.body_jntadr[payload]] == mujoco.mjtJoint.mjJNT_FREE
        centers = []
        for q in configurations:
            data.qpos[runtime.qpos_indices] = q
            mujoco.mj_kinematics(model, data)
            if free:
                pose = np.eye(4)
                pose[:3, :3] = data.xmat[controller.base_id].reshape(3, 3)
                pose[:3, 3] = data.xpos[controller.base_id]
                relative = controller._relative(payload) if controller.mode == 'physical' else controller.relative_pose
                pose = pose @ relative
                address = model.jnt_qposadr[model.body_jntadr[payload]]
                data.qpos[address:address + 3] = pose[:3, 3]
                data.qpos[address + 3:address + 7] = Rotation.from_matrix(pose[:3, :3]).as_quat()[[3, 0, 1, 2]]
                mujoco.mj_kinematics(model, data)
            rotations = data.xmat[self.sphere_bodies].reshape(-1, 3, 3)
            centers.append(np.einsum('nij,nj->ni', rotations, self.spheres[:, :3]) + data.xpos[self.sphere_bodies])
        self.stats['configurations'] += len(configurations)
        return np.asarray(centers)

    def _evaluate(self, points, gripper_width=None):
        centers = self._centers(points, gripper_width)
        group_centers = np.add.reduceat(centers, self.group_starts, axis=1) / self.group_counts[None,:,None]
        group_gap = np.linalg.norm(group_centers[:,:,None,:] - group_centers[:,None,:,:], axis=-1)
        group_gap -= self.group_radii[:,None] + self.group_radii[None,:]
        possible = np.any(group_gap <= self.self_group_limits[None,:,:] + 1.e-8, axis=0).reshape(-1)
        self_selection = (np.flatnonzero(possible[self.self_pair_groups]) if getattr(self, 'broadphase', True)
                          else np.arange(len(self.self_pairs[0])))
        aa, bb, limits = self.self_pairs
        aa, bb, limits = aa[self_selection], bb[self_selection], limits[self_selection]
        distances = np.linalg.norm(centers[:, aa] - centers[:, bb], axis=-1) - self.spheres[aa, 3] - self.spheres[bb, 3]
        delta = group_centers[:,:,None,:] - self.world_centers[None,None,:,:]
        local = np.einsum('bgwi,wij->bgwj', delta, self.world_rotations)
        q = np.abs(local) - self.world_half[None,None,:,:]
        gap = np.linalg.norm(np.maximum(q,0),axis=-1) + np.minimum(np.max(q,axis=-1),0) - self.group_radii[None,:,None]
        possible = np.any(gap <= self.world_group_limits[None,:,:] + 1.e-8, axis=0).reshape(-1)
        world_selection = (np.flatnonzero(possible[self.world_pair_groups]) if getattr(self, 'broadphase', True)
                           else np.arange(len(self.world_pairs[0])))
        wa, wb, wlimits = self.world_pairs
        wa, wb, wlimits = wa[world_selection], wb[world_selection], wlimits[world_selection]
        delta = centers[:, wa] - self.world_centers[wb]
        local = np.einsum('bpi,pij->bpj', delta, self.world_rotations[wb])
        q = np.abs(local) - self.world_half[wb]
        world = np.linalg.norm(np.maximum(q, 0), axis=-1) + np.minimum(np.max(q, axis=-1), 0) - self.spheres[wa, 3]
        distances = np.concatenate((distances, world), axis=1)
        thresholds = np.r_[limits, wlimits]
        violating = distances <= thresholds[None, :] + 1.e-9
        # Proxies only reject distant pairs. Confirm every overlap against
        # source convex geometry, including self-collision and payload pairs.
        for row in np.flatnonzero(np.any(violating, axis=1)):
            candidates = {}
            for j in np.flatnonzero(violating[row]):
                if j < len(aa):
                    a = int(self.sphere_geoms[aa[j]])
                    b = int(self.sphere_geoms[bb[j]])
                else:
                    offset = j - len(aa)
                    a = int(self.sphere_geoms[wa[offset]])
                    b = int(self.world[wb[offset]]['id'])
                candidates.setdefault((a, b), []).append(j)
            import mujoco
            self._centers([points[row]], gripper_width)
            for (a, b), indices in candidates.items():
                gaps, collision = [], False
                for source in self.geometries[a]['source_geoms']:
                    for other in self.geometries[b]['source_geoms']:
                        limit = self.source_limits[source, other]
                        if not np.isfinite(limit):
                            continue
                        distance = mujoco.mj_geomDistance(self.checker.backend.model, self._data,
                                                         source, other, max(1., limit + 1.), None)
                        self.stats['narrowphase_pairs'] = self.stats.get('narrowphase_pairs', 0) + 1
                        gaps.append(distance)
                        collision |= distance < limit - 1.e-9
                violating[row, indices] = collision
                distances[row, indices] = min(gaps, default=np.inf)
        hits = np.flatnonzero(np.any(violating, axis=1))
        if not len(hits):
            return CollisionResult(False, float(np.min(distances, initial=np.inf)), ())
        row = int(hits[0])
        contacts = []
        for index in np.flatnonzero(violating[row])[:64]:
            if index < len(aa):
                a, b = self.sphere_geoms[aa[index]], self.sphere_geoms[bb[index]]
                own = True
            else:
                j = index - len(aa)
                a, b = self.sphere_geoms[wa[j]], self.world[wb[j]]['id']
                own = False
            contacts.append(dict(geom1=self.geometries[a]['body_name'], geom2=self.geometries[b]['body_name'],
                                 distance=float(distances[row, index]), self_collision=own, geometry_source='source_convex_geometry'))
        return CollisionResult(True, float(np.min(distances[:row + 1], initial=np.inf)), tuple(contacts))

    def check(self, joints, *, safety_distance=0., allowed_geom_ids=None, gripper_width=None):
        points = self._validate(np.asarray(joints, dtype=float).reshape(1, -1), 1., safety_distance)
        self.prepare(dict(safety_distance=safety_distance), allowed_geom_ids=allowed_geom_ids, gripper_width=gripper_width)
        result = self._evaluate(points, gripper_width)
        self._assert_current()
        return result

    def _assert_current(self):
        from collision.planning_policy import planning_signature
        if self._scope_state is not None:
            return
        if planning_signature(self.checker.backend, self.checker) != self._key[0]:
            self._paths.clear()
            raise RuntimeError('Scene or policy changed during proxy collision validation')

    def _validate(self, points, resolution, safety_distance):
        count = len(self.checker.backend.qpos_indices)
        if points.ndim != 2 or points.shape[1] != count or not len(points) or not np.isfinite(points).all():
            raise ValueError('Proxy path requires finite joint vectors')
        if not np.isfinite(resolution) or resolution <= 0 or not np.isfinite(safety_distance):
            raise ValueError('Proxy clearance and positive resolution must be finite')
        bounds = np.asarray(self.checker.backend.joint_limits)
        if np.any(points < bounds[:, 0] - 1.e-9) or np.any(points > bounds[:, 1] + 1.e-9):
            excess = np.maximum(bounds[:, 0] - points, points - bounds[:, 1])
            row, joint = np.unravel_index(np.argmax(excess), excess.shape)
            from planning.common.errors import PlanningError
            names = getattr(self.checker.backend, 'joint_names', ())
            name = names[joint] if joint < len(names) else f'joint{joint + 1}'
            raise PlanningError('Collision query joint state violates joint limits.',
                code='JOINT_LIMIT_VIOLATION', recoverable=True,
                details={'joints': [{'joint': name, 'value': float(points[row, joint]),
                    'lower': float(bounds[joint, 0]), 'upper': float(bounds[joint, 1])}],
                    'waypoint_index': int(row)})
        return points

    def check_straight_execution_path(self, waypoints, *, resolution, safety_distance):
        """Certify blocks of dense collinear samples; recheck uncertain samples normally."""
        import mujoco
        points = self._validate(np.asarray(waypoints, dtype=float), resolution, safety_distance)
        runtime = self.checker.backend
        def ordinary(path):
            return self.check_path(path, resolution=resolution, safety_distance=safety_distance)
        if (len(points) < 32 or runtime.gripper_controller.held_name or self.lift_bounds
                or getattr(self.checker, 'sliding_support', None) is not None):
            return ordinary(points)
        delta = points[-1] - points[0]
        axis = np.argmax(np.abs(delta))
        if abs(delta[axis]) < 1.e-12:
            return ordinary(points)
        u = (points[:, axis] - points[0, axis]) / delta[axis]
        if (np.any(np.diff(u) < -1.e-12) or np.max(np.abs(np.diff(points, axis=0))) > resolution
                or np.max(np.abs(points - (points[0] + u[:, None] * delta))) > 1.e-10):
            return ordinary(points)

        self.prepare(dict(safety_distance=safety_distance))
        model = runtime.model
        pairs = [(a, b, limit) for (a, b), limit in self.source_limits.items()
                 if a < b and np.isfinite(limit)]
        probe = mujoco.MjData(model)
        probe.qpos[:] = runtime.data.qpos
        probe.mocap_pos[:] = runtime.data.mocap_pos
        probe.mocap_quat[:] = runtime.data.mocap_quat
        minimum = float('inf')
        if pairs:
            aa, bb = np.asarray([(a, b) for a, b, _ in pairs], dtype=int).T
            limits = np.asarray([limit for _, _, limit in pairs])
            radii = model.geom_rbound
            unbounded = (model.geom_type == mujoco.mjtGeom.mjGEOM_PLANE) | (radii <= 0)
            for offset in range(0, len(points), 32):
                block = points[offset:offset + 32]
                positions, rotations = [], []
                for q in block:
                    probe.qpos[runtime.qpos_indices] = q
                    mujoco.mj_kinematics(model, probe)
                    positions.append(probe.geom_xpos.copy())
                    rotations.append(probe.geom_xmat.copy())
                # The last sample is the anchor. Translation plus the Frobenius
                # norm of the rotation difference times enclosing radius bounds
                # the displacement of every surface point at each original sample.
                translation = np.linalg.norm(positions - probe.geom_xpos, axis=2)
                rotation = np.linalg.norm(rotations - probe.geom_xmat, axis=2)
                moved = np.max(translation + rotation * radii, axis=0)
                moved[unbounded & np.any(rotation > 0, axis=0)] = np.inf
                bound = moved[aa] + moved[bb]
                gap = np.linalg.norm(probe.geom_xpos[aa] - probe.geom_xpos[bb], axis=1) - radii[aa] - radii[bb]
                gap[unbounded[aa] | unbounded[bb]] = -np.inf
                lower = gap - bound
                for j in np.flatnonzero(lower <= limits + 1.e-8):
                    if not np.isfinite(bound[j]):
                        break
                    cutoff = max(.005, limits[j] + bound[j] + .001)
                    exact = mujoco.mj_geomDistance(model, probe, aa[j], bb[j], cutoff, None)
                    lower[j] = exact - bound[j]
                    if lower[j] <= limits[j] + 1.e-8:
                        break
                if np.any(lower <= limits + 1.e-8):
                    result = ordinary(block)
                    if result.in_collision:
                        return result
                    minimum = min(minimum, result.minimum_distance)
                else:
                    minimum = min(minimum, float(lower.min()))
        self._assert_current()
        return CollisionResult(False, minimum, ())

    def check_path(self, waypoints, *, resolution=.05, safety_distance=0., allowed_geom_ids=None):
        points = self._validate(np.asarray(waypoints, dtype=float), resolution, safety_distance)
        self.prepare(dict(safety_distance=safety_distance), allowed_geom_ids=allowed_geom_ids)
        self.stats['path_queries'] += 1
        key = (points.shape, points.tobytes(), float(resolution), float(safety_distance))
        if key in self._paths:
            self.stats['path_hits'] += 1
            self._paths.move_to_end(key)
            return deepcopy(self._paths[key])
        batch, minimum = [], float('inf')
        def samples():
            yield points[0]
            for a, z in zip(points[:-1], points[1:]):
                count = max(1, int(np.ceil(np.max(np.abs(z - a)) / max(resolution, 1.e-9))))
                for j in range(1, count + 1):
                    yield z if j == count else a + (j / count) * (z - a)
        size = int(self.options['batch_size'])
        if size < 1 or size > 256:
            raise ValueError('Proxy batch_size must be in [1, 256]')
        for q in samples():
            batch.append(q)
            if len(batch) == size:
                result = self._evaluate(batch)
                minimum = min(minimum, result.minimum_distance)
                if result.in_collision:
                    self._assert_current()
                    return CollisionResult(True, minimum, result.contacts)
                batch = []
        if batch:
            result = self._evaluate(batch)
            minimum = min(minimum, result.minimum_distance)
            if result.in_collision:
                self._assert_current()
                return CollisionResult(True, minimum, result.contacts)
        result = CollisionResult(False, minimum, ())
        self._assert_current()
        self._paths[key] = result
        while len(self._paths) > 32:
            self._paths.popitem(last=False)
        return result
