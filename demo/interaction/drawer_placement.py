"""Vertical placement through the exposed part of a sliding drawer in the live scene."""

from dataclasses import dataclass
from itertools import product

import mujoco
import numpy as np

from demo.interaction.object_library import GraspResolutionError

_SIGNS = np.asarray(list(product((-1., 1.), repeat=3)))
_UP = np.array([0., 0., 1.])
_CLEARANCE = .003
_CENTER_OUTWARD_OFFSET_M = .030
DEFAULT_HELD_OBJECT_HEIGHT_MM = 100.


def _subtree(model, root):
    bodies = {root}
    for body in range(root + 1, model.nbody):
        if model.body_parentid[body] in bodies:
            bodies.add(body)
    return bodies


def _collision_geoms(model, bodies):
    return [i for i, body in enumerate(model.geom_bodyid)
            if body in bodies and (model.geom_contype[i] or model.geom_conaffinity[i])]


def _world_vertices(model, data, geom):
    if model.geom_type[geom] == mujoco.mjtGeom.mjGEOM_MESH:
        mesh = model.geom_dataid[geom]
        start = model.mesh_vertadr[mesh]
        local = model.mesh_vert[start:start + model.mesh_vertnum[mesh]]
    else:
        center, half = model.geom_aabb[geom].reshape(2, 3)
        local = center + _SIGNS * half
    return local @ data.geom_xmat[geom].reshape(3, 3).T + data.geom_xpos[geom]


@dataclass
class DrawerOpening:
    joint: str
    bodies: set
    travel: float
    axes: np.ndarray
    lower: np.ndarray
    upper: np.ndarray
    floor_z: float
    rim_z: float

    def world_bounds(self):
        low = np.r_[self.lower, self.floor_z]
        high = np.r_[self.upper, self.rim_z]
        corners = np.array(list(product(*zip(low, high)))) @ self.axes
        return corners.min(axis=0), corners.max(axis=0)

    @property
    def downward_rotation(self):
        # Grasp Y is jaw opening. Align the fingers across the wide side of the drawer.
        return np.column_stack((-self.axes[0], self.axes[1], -_UP))

    def estimate(self, observed=None, *, held_object_height_mm=DEFAULT_HELD_OBJECT_HEIGHT_MM):
        """Choose a point on the active drawer floor without inspecting the payload."""
        minimum = self.lower + _CLEARANCE
        maximum = self.upper - _CLEARANCE
        if np.any(minimum > maximum):
            raise GraspResolutionError('活动抽屉露出口过小，无法确定放置点')
        if observed is None:
            xy = (minimum + maximum) / 2
            xy[0] = min(xy[0] + _CENTER_OUTWARD_OFFSET_M, maximum[0])
        else:
            point = np.array([observed[k] for k in 'xyz'])
            xy = (self.axes @ point)[:2]
            if not (np.all(xy >= minimum) and np.all(xy <= maximum)
                    and self.floor_z - .005 <= point[2] <= self.rim_z):
                raise GraspResolutionError('视觉点不在活动抽屉露出口内')
        target = np.r_[xy, self.floor_z] @ self.axes
        depth = self.rim_z - self.floor_z
        if depth <= _CLEARANCE or not np.isfinite(target).all():
            raise GraspResolutionError('抽屉底板或释放深度无效')
        return dict(world_point=dict(zip('xyz', map(float, target))), frame='world', point_type='place',
                    position_source='drawer_opening_center' if observed is None else 'drawer_opening_rgbd',
                    held_object_height_mm=held_object_height_mm,
                    placement_height_offset_m=held_object_height_mm / 1000., drawer_opening=dict(
                        joint=self.joint, travel_m=self.travel, axes=self.axes.tolist(),
                        lower=self.lower.tolist(), upper=self.upper.tolist(), floor_z=self.floor_z,
                        rim_z=self.rim_z))


def opened_drawer(backend, name):
    model, data = backend.model, backend.data
    cabinet = _subtree(model, backend.object_ids[name])
    active = []
    for j, body in enumerate(model.jnt_bodyid):
        if body not in cabinet or model.jnt_type[j] != mujoco.mjtJoint.mjJNT_SLIDE:
            continue
        lo, hi = model.jnt_range[j]
        if not model.jnt_limited[j] or min(abs(lo), abs(hi)) > .001:
            raise GraspResolutionError('无法确认抽屉关节的关闭端点')
        closed = lo if abs(lo) < abs(hi) else hi
        delta = float(data.qpos[model.jnt_qposadr[j]] - closed)
        if abs(delta) > .005:
            active.append((j, body, delta))
    if len(active) != 1:
        raise GraspResolutionError(f'实际打开的抽屉层数为 {len(active)}，无法唯一定位开口')
    j, body, delta = active[0]
    outward = data.xaxis[j].copy() * np.sign(delta)
    if abs(outward[2]) > .02:
        raise GraspResolutionError('抽屉滑轨不水平')
    outward[2] = 0
    outward /= np.linalg.norm(outward)
    axes = np.array([outward, np.cross(_UP, outward), _UP])
    moving = _subtree(model, body)
    boxes = {}
    for g in _collision_geoms(model, cabinet):
        if model.geom_type[g] == mujoco.mjtGeom.mjGEOM_BOX:
            points = _world_vertices(model, data, g) @ axes.T
            boxes[g] = points.min(axis=0), points.max(axis=0)
    panels = [g for g, (a, b) in boxes.items() if model.geom_bodyid[g] in moving
              and (b-a)[2] < .25 * min((b-a)[:2])]
    if not panels:
        raise GraspResolutionError('未找到活动抽屉底板')
    floor = max(panels, key=lambda g: np.prod((boxes[g][1]-boxes[g][0])[:2]))
    a, b = boxes[floor]
    lower, upper = a[:2].copy(), b[:2].copy()
    lower[0] = max(lower[0], upper[0] - abs(delta))
    middle = (a+b)/2
    rim = []
    for g, (p, q) in boxes.items():
        if q[2] <= b[2] + .002:
            continue
        if model.geom_bodyid[g] not in moving:
            if p[1] <= middle[1] <= q[1] and p[0] < upper[0]:
                lower[0] = max(lower[0], q[0])
            continue
        for axis in (0, 1):
            other = 1-axis
            if p[other] <= middle[other] <= q[other] and q[axis]-p[axis] < .25*(b[axis]-a[axis]):
                if p[axis] >= middle[axis]:
                    upper[axis] = min(upper[axis], p[axis])
                elif q[axis] <= middle[axis]:
                    lower[axis] = max(lower[axis], q[axis])
                rim.append(q[2])
    if not rim or np.any(lower >= upper):
        raise GraspResolutionError('活动抽屉没有可确认的露出口')
    return DrawerOpening(model.joint(j).name, moving, abs(delta), axes, lower, upper, float(b[2]), float(min(rim)))

def nearby_release_points(resolved):
    """Try the cached release first, then bounded neighbours of the original point."""
    evidence = resolved['visual_estimate']
    opening = evidence['drawer_opening']
    axes = np.asarray(opening['axes'])
    anchor = evidence.get('drawer_search_origin', evidence['world_point'])
    origin = np.array([anchor[k] for k in 'xyz'])
    xy = (axes @ origin)[:2]
    base_height = evidence['held_object_height_mm'] / 1000.
    source = resolved['candidates'][0]
    calibration = np.linalg.inv(resolved['control_from_grasp'])
    pose = np.array(source['world_from_grasp'])
    seen = {tuple(pose[:3, 3].round(6))}
    yield resolved
    offsets = [(x, y, z) for x in (0, -1, 1, -2, 2, -3, 3)
               for y in (0, -1, 1, -2, 2) for z in (0, 1, 2)]
    for x, y, z in sorted(offsets, key=lambda d: sum(i*i for i in d)):
        local = xy + np.array([x, y]) * .01
        if (np.any(local < np.asarray(opening['lower']) + _CLEARANCE)
                or np.any(local > np.asarray(opening['upper']) - _CLEARANCE)):
            continue
        surface = np.r_[local, opening['floor_z']] @ axes
        height = base_height + .01*z
        shifted = pose.copy()
        shifted[:3, 3] = surface + [0., 0., height]
        key = tuple(shifted[:3, 3].round(6))
        if key in seen:
            continue
        seen.add(key)
        candidate = dict(source, world_from_grasp=shifted.tolist(),
                         world_from_control=(shifted @ calibration).tolist(), placement_height_offset_m=height)
        yield dict(resolved, candidates=[candidate], visual_estimate=dict(evidence,
                   drawer_search_origin=anchor, world_point=dict(zip('xyz', surface.tolist())),
                   placement_height_offset_m=height))
