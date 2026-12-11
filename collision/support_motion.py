"""Kinematic prediction for objects resting on a grasped sliding support."""

from dataclasses import dataclass
from contextlib import contextmanager
from copy import copy, deepcopy

import mujoco
import numpy as np


@contextmanager
def released_handle_scene(checker, handle, grasp_q, end_q):
    """Freeze the predicted mechanism and supported objects at stroke end on scratch data."""
    from demo.interaction.table_clearance import set_static_gripper_width
    from planning.common.errors import PlanningError

    live = checker.backend
    preview = copy(live)
    model = live.model
    data = preview.data = deepcopy(live.data)
    controller = preview.gripper_controller = copy(live.gripper_controller)
    controller.runtime, controller.data = preview, data
    controller.held_name = handle
    data.qpos[live.qpos_indices] = grasp_q
    mujoco.mj_forward(model, data)
    support = SlidingSupport.from_contacts(preview)
    body = live.object_ids[handle]
    while body and not model.body_jntnum[body]:
        body = int(model.body_parentid[body])
    joint = int(model.body_jntadr[body])
    if not body or model.body_jntnum[body] != 1:
        raise PlanningError('Cannot predict released handle without a single mechanism joint')
    axis = data.xaxis[joint].copy()
    anchor = data.xanchor[joint].copy()
    start = data.xpos[controller.base_id].copy()
    data.qpos[live.qpos_indices] = end_q
    mujoco.mj_kinematics(model, data)
    end = data.xpos[controller.base_id]
    if model.jnt_type[joint] == mujoco.mjtJoint.mjJNT_SLIDE:
        displacement = (end - start) @ axis
    elif model.jnt_type[joint] == mujoco.mjtJoint.mjJNT_HINGE:
        a, b = start - anchor, end - anchor
        a, b = a - axis * (axis @ a), b - axis * (axis @ b)
        displacement = np.arctan2(axis @ np.cross(a, b), a @ b)
    else:
        raise PlanningError('Unsupported handle joint for retreat prediction')
    address = model.jnt_qposadr[joint]
    initial = data.qpos[address]
    final = initial + displacement
    if model.jnt_limited[joint]:
        final = np.clip(final, *model.jnt_range[joint])
    data.qpos[address] = final
    for payload in support.objects if support else ():
        pos = model.jnt_qposadr[model.body_jntadr[payload]]
        data.qpos[pos:pos + 3] += (final - initial) * axis
    controller.held_name = None
    preview.contact_target = preview.contact_target_object_id = None
    set_static_gripper_width(model, data, controller.maximum_width, controller.maximum_width)
    mujoco.mj_forward(model, data)
    checker.backend = preview
    try:
        yield preview
    finally:
        checker.backend = live
        checker._query_cache.clear()
        checker._pair_key = None


def sliding_support_contacts(model, data):
    """Map free bodies to their unique load-bearing sliding link this frame."""
    supports = {}
    for contact in data.contact:
        if contact.efc_address < 0 or abs(contact.frame[2]) < .7:
            continue
        lower, upper = map(int, contact.geom)
        if contact.frame[2] < 0:
            lower, upper = upper, lower
        body = int(model.body_weldid[model.geom_bodyid[upper]])
        joint = model.body_jntadr[body]
        if model.body_jntnum[body] and model.jnt_type[joint] == mujoco.mjtJoint.mjJNT_FREE:
            supports.setdefault(body, set()).add(int(model.body_weldid[model.geom_bodyid[lower]]))
    result = {}
    for body, candidates in supports.items():
        if len(candidates) == 1:
            support = next(iter(candidates))
            if (model.body_jntnum[support] == 1 and
                    model.jnt_type[model.body_jntadr[support]] == mujoco.mjtJoint.mjJNT_SLIDE):
                result[body] = support
    return result


def observe_sliding_supports(model, data, held_name=None):
    relations = {}
    for body, support in sliding_support_contacts(model, data).items():
        name = model.body(body).name
        if name == held_name:
            continue
        inverse_rotation = data.xmat[support].reshape(3, 3).T
        relative = np.eye(4)
        relative[:3, :3] = inverse_rotation @ data.xmat[body].reshape(3, 3)
        relative[:3, 3] = inverse_rotation @ (data.xpos[body] - data.xpos[support])
        relations[name] = {'support_link': model.body(support).name,
                           'support_from_object': relative.tolist()}
    return relations


@dataclass(frozen=True)
class SlidingSupport:
    joint: int
    objects: tuple
    bodies: frozenset
    support_bodies: frozenset

    @classmethod
    def from_contacts(cls, backend):
        model, data = backend.model, backend.data
        root = backend.object_ids.get(backend.gripper_controller.held_name)
        if root is None:
            return None
        while root and not model.body_jntnum[root]:
            root = int(model.body_parentid[root])
        joint = int(model.body_jntadr[root])
        if model.body_jntnum[root] != 1 or model.jnt_type[joint] != mujoco.mjtJoint.mjJNT_SLIDE:
            return None
        # Weld IDs include rigid children such as separate handle/floor bodies.
        support = model.body_weldid[root]
        objects = tuple(sorted(body for body, link in sliding_support_contacts(model, data).items()
                               if link == support))
        if not objects:
            return None
        bodies = frozenset(i for i in range(model.nbody) if model.body_weldid[i] in objects)
        support_bodies = frozenset(np.flatnonzero(model.body_weldid == support))
        return cls(joint, objects, bodies, support_bodies)

    def position_probe(self, backend, probe):
        model, live = backend.model, backend.data
        axis = live.xaxis[self.joint]
        base = backend.gripper_controller.base_id
        delta = float((probe.xpos[base] - live.xpos[base]) @ axis)
        address = model.jnt_qposadr[self.joint]
        start = live.qpos[address]
        end = start + delta
        if model.jnt_limited[self.joint]:
            end = np.clip(end, *model.jnt_range[self.joint])
        probe.qpos[address] = end
        for body in self.objects:
            pos = model.jnt_qposadr[model.body_jntadr[body]]
            probe.qpos[pos:pos + 3] = live.qpos[pos:pos + 3] + (end - start) * axis
        mujoco.mj_kinematics(model, probe)
