"""Freeze the articulated checker's effective pair rules for another planner.

Backend hand-off exclusions are deliberately not exported as permissions.
The articulated pair builder remains the authority for contact allowances.
"""
from __future__ import annotations

from collections import OrderedDict
from copy import copy
import hashlib
import json

import numpy as np
from demo.interaction.carrying_safety import payload_pair_limit


def planning_signature(runtime, checker, *, include_state=True, include_proxy_bounds=True) -> str:
    """Hash exact validation state, or reusable model/policy inputs only.

    Omitting state never authorizes reuse of a collision result: FK, world poses,
    scene revision and full before/after guards still have to be refreshed.
    """
    digest = hashlib.sha256()
    digest.update(repr(getattr(getattr(checker, 'planning_proxy', None), 'options', None)).encode())
    if include_proxy_bounds:
        digest.update(repr(getattr(getattr(checker, 'planning_proxy', None), 'lift_bounds', None)).encode())
    for owner, names in ((runtime.data, ('qpos', 'mocap_pos', 'mocap_quat') if include_state else ()),
            (runtime.model, ('qpos0', 'body_mocapid', 'body_pos', 'body_quat', 'body_parentid', 'jnt_pos', 'jnt_axis',
                'jnt_type', 'jnt_range', 'site_pos', 'site_quat', 'geom_pos', 'geom_quat',
                'geom_size', 'geom_type', 'geom_bodyid', 'geom_contype', 'geom_conaffinity',
                'mesh_vert', 'mesh_face', 'mesh_vertadr', 'mesh_vertnum',
                'mesh_faceadr', 'mesh_facenum', 'geom_dataid', 'body_weldid',
                'body_jntadr', 'body_jntnum', 'jnt_qposadr', 'site_bodyid', 'exclude_signature'))):
        for name in names:
            value = np.asarray(getattr(owner, name, ()))
            digest.update(name.encode())
            digest.update(str((value.shape, value.dtype)).encode())
            digest.update(value.tobytes())
    controller = runtime.gripper_controller
    for owner, names in ((runtime, ('contact_target', 'contact_target_object_id')),
            (controller, ('held_name', 'base_id', 'mode', 'relative_pose', '_holding')),
            (checker, ('scene_revision', 'allow_gripper_environment_contact', 'support_geoms',
                '_lift_clearance_pairs', '_lift_ignored_payload_geoms', 'allowed_target_names',
                '_physical_closure_target', '_ignore_collisions', 'excluded', 'adjacent',
                '_arm_environment_geom_pairs',
                'carrying_safety_distance',
                'geoms', 'tool_geoms', 'robot_bodies', 'dynamic_names', 'body_names',
                '_lift_ignored_payload_names', 'tcp_site_id')),
            (runtime, ('base_id', 'joint_ids', 'qpos_indices', 'joint_names', 'joint_limits', 'object_ids'))):
        for name in names:
            if not include_state and name == 'scene_revision':
                continue
            value = getattr(owner, name, None)
            digest.update(name.encode())
            digest.update(value.tobytes() if isinstance(value, np.ndarray) else repr(value).encode())
    scene = getattr(getattr(runtime, 'resources', None), 'scene', {})
    digest.update(repr([(obj.get('object_id_in_scene'), obj.get('object_name_in_scene'))
                        for obj in scene.get('objects', ())]).encode())
    return digest.hexdigest()

def _pair_topology(checker):
    """Cache exact geometry/body relations; policy and poses are applied later."""
    model = checker.backend.model
    geoms = np.asarray(checker.geoms, dtype=int)
    bodies = np.asarray(model.geom_bodyid)[geoms]
    welds = np.asarray(model.body_weldid)[bodies]
    key = (id(model), geoms.tobytes(), bodies.tobytes(), welds.tobytes(),
           frozenset(checker.robot_bodies), frozenset(checker.adjacent),
           frozenset(checker.excluded), tuple(checker.body_names),
           frozenset(checker.tool_geoms), frozenset(checker.dynamic_names))
    cached = getattr(checker, '_frozen_pair_topology', None)
    if cached is not None and cached[0] == key:
        return cached[1]
    i, j = np.triu_indices(len(geoms), 1)
    a, b, ba, bb = geoms[i], geoms[j], bodies[i], bodies[j]
    robot_a = np.isin(ba, list(checker.robot_bodies))
    robot_b = np.isin(bb, list(checker.robot_bodies))
    gripper = np.array([name.startswith('robotiq_2f85') for name in checker.body_names])
    adjacent = {tuple(sorted(pair)) for pair in checker.adjacent}
    excluded = {tuple(sorted(pair)) for pair in checker.excluded}
    # Body-pair predicates are evaluated once per unique body pair, not per mesh part.
    relation = {}
    for x, y in set(zip(ba.tolist(), bb.tolist())):
        relation[x, y] = (tuple(sorted((int(model.body_weldid[x]), int(model.body_weldid[y])))) in adjacent
                         or tuple(sorted((x, y))) in excluded)
    rigid = (ba == bb) | ((robot_a & robot_b) & ((welds[i] == welds[j]) |
                     np.array([relation[x, y] for x, y in zip(ba, bb)])))
    result = (a, b, ba, bb, robot_a, robot_b, rigid,
              robot_a & robot_b & gripper[ba] & gripper[bb])
    checker._frozen_pair_topology = (key, result)
    return result


def freeze_policy(checker, joints, safety_distance: float, *, avoid_collision: bool = True,
                  gripper_width=None, allowed_geom_ids=None) -> tuple[dict, object]:
    """Return a JSON policy and an independent, current kinematic probe."""
    import mujoco

    requested_avoid_collision = bool(avoid_collision)
    while '_checker' in vars(checker):
        avoid_collision = avoid_collision and not bool(getattr(checker, '_ignore_collisions', False))
        checker = checker._checker
    if not hasattr(checker, 'tool_geoms') or not hasattr(checker, 'backend'):
        raise ValueError('Runtime pair-policy export requires the articulated collision checker')
    probe = copy(checker)
    probe.probe = mujoco.MjData(checker.backend.model)
    probe._query_cache = OrderedDict()
    # The live checker may already have a PlanningProxy.  A policy-only probe
    # must build the articulated pair list itself; delegating to the copied
    # proxy would skip that list and leave ``_pairs`` unset.
    probe.planning_proxy = None
    probe._pair_key = None
    probe._policy_only = True
    extra = {}
    if gripper_width is not None:
        extra['gripper_width'] = gripper_width
    if allowed_geom_ids is not None:
        extra['allowed_geom_ids'] = allowed_geom_ids
    probe.check(joints, safety_distance=safety_distance, **extra)
    model = checker.backend.model
    # Some lightweight backends do not expose an articulated pair array during
    # initialization.  The frozen policy still remains safe (all unlisted
    # pairs retain the requested distance limit); do not fail the whole control
    # request merely while collecting optional pair metadata.
    articulated = {frozenset((int(a), int(b))): bool(support)
                   for a, b, support in getattr(probe, '_pairs', ())}
    allowed, thresholds, base_thresholds = [], [], []
    allowed_names = set(getattr(checker, 'allowed_target_names', ())) | set(map(str, allowed_geom_ids or ()))
    # The runtime target is sometimes carried only as an object id (the web
    # bridge deliberately does not expose an internal body name).  Resolve it
    # against the scene before freezing the policy so the planning proxy gets
    # the same narrow gripper->target allowance as the articulated checker.
    runtime = checker.backend
    target_object_id = (getattr(runtime, 'contact_target_object_id', None)
                        or getattr(checker, '_physical_closure_target', None))
    if target_object_id is not None:
        for obj in getattr(getattr(runtime, 'resources', None), 'scene', {}).get('objects', ()):
            if str(obj.get('object_id_in_scene')) != str(target_object_id):
                continue
            for key in ('object_name_in_scene',):
                if obj.get(key):
                    allowed_names.add(str(obj[key]))
            for component in obj.get('components', ()):
                if component.get('component_type') == 'Semantic':
                    semantic = component.get('properties', {}) or {}
                    if semantic.get('semantic_name'):
                        allowed_names.add(str(semantic['semantic_name']))
            break
    if getattr(runtime, 'contact_target', None):
        allowed_names.add(str(runtime.contact_target))
    held = getattr(checker.backend.gripper_controller, 'held_name', None)
    held_body = getattr(checker.backend, 'object_ids', {}).get(held)
    attached_bodies = set()
    if held_body is not None:
        joint = int(model.body_jntadr[held_body])
        if joint >= 0 and model.jnt_type[joint] == mujoco.mjtJoint.mjJNT_FREE:
            for body in range(1, model.nbody):
                ancestor = body
                while ancestor:
                    if ancestor == held_body:
                        attached_bodies.add(body)
                        break
                    ancestor = int(model.body_parentid[ancestor])
    planned_bodies = checker.robot_bodies | attached_bodies
    moving = checker.tool_geoms | {
        g for g in checker.geoms if checker.body_names[int(model.geom_bodyid[g])] in checker.dynamic_names
        or int(model.geom_bodyid[g]) in attached_bodies
    }
    lift_ignored = getattr(checker, '_lift_ignored_payload_geoms', ())
    body_ids = {int(model.geom_bodyid[g]) for g in checker.geoms}
    named_bodies = set()
    for body in body_ids:
        ancestor = body
        while ancestor:
            if checker.body_names[ancestor] in allowed_names:
                named_bodies.add(body)
                break
            ancestor = int(model.body_parentid[ancestor])
    aa, zz, ba, bb, robot_a, robot_b, rigid, internal = _pair_topology(checker)
    relevant = np.isin(ba, list(planned_bodies)) | np.isin(bb, list(planned_bodies))
    moving_pair = np.isin(aa, list(moving)) | np.isin(zz, list(moving))
    articulated_keys = set(articulated)
    dynamic_ignored = np.fromiter((frozenset((int(a), int(b))) not in articulated_keys
                                  for a, b in zip(aa[moving_pair], zz[moving_pair])), dtype=bool)
    ignored = rigid | np.isin(ba, list(named_bodies)) | np.isin(bb, list(named_bodies))
    ignored |= ~(robot_a | robot_b) & (ba != held_body) & (bb != held_body)
    ignored[moving_pair] = dynamic_ignored
    ignored |= internal | np.isin(aa, list(lift_ignored)) | np.isin(zz, list(lift_ignored))
    arm_pairs = getattr(checker, '_arm_environment_geom_pairs', ())
    if arm_pairs:
        ignored |= np.fromiter((frozenset((int(a), int(b))) in arm_pairs for a, b in zip(aa, zz)), dtype=bool)
    if not avoid_collision:
        ignored[:] = True
    allowed = np.column_stack((aa[relevant & ignored], zz[relevant & ignored])).tolist()
    for a, b, first_body, second_body in zip(aa[relevant & ~ignored], zz[relevant & ~ignored],
                                            ba[relevant & ~ignored], bb[relevant & ~ignored]):
        a, b = int(a), int(b)
        pair = frozenset((a, b))
        limit = payload_pair_limit(safety_distance, getattr(checker, 'carrying_safety_distance', 0.),
                                   int(first_body), int(second_body), attached_bodies, checker.robot_bodies,
                                   support=articulated.get(pair, False))
        if limit != float(safety_distance):
            base_thresholds.append([a, b, limit])
        initial = getattr(checker, '_lift_clearance_pairs', {}).get(pair)
        if initial is not None:
            bound = initial - 1e-6 if initial < 0 else max(0., initial - 1e-6)
            limit = min(limit, float(bound))
        if limit != float(safety_distance):
            thresholds.append([a, b, limit])
    result = {
        'schema_version': 1, 'safety_distance': float(safety_distance),
        'avoid_collision': requested_avoid_collision, 'collision_override': not avoid_collision,
        'allowed_pairs': allowed,
        'arm_environment_pairs': [sorted(pair) for pair in sorted(
            getattr(checker, '_arm_environment_geom_pairs', ()), key=lambda pair: tuple(sorted(pair)))],
        'distance_overrides': thresholds, 'scene_revision': int(getattr(checker, 'scene_revision', 0)),
        'base_distance_overrides': base_thresholds,
        'held_name': getattr(checker.backend.gripper_controller, 'held_name', None),
        'contact_target': getattr(checker.backend, 'contact_target', None),
        'allow_gripper_environment_contact': bool(checker.allow_gripper_environment_contact),
        'lift_ignored_geoms': sorted(getattr(checker, '_lift_ignored_payload_geoms', ())),
        'support_geoms': sorted(checker.support_geoms),
        'initial_clearance_pairs': [[*sorted(pair), float(gap)] for pair, gap in
                                    getattr(checker, '_lift_clearance_pairs', {}).items()],
    }
    result['fingerprint'] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return result, probe.probe


def pair_limit(policy: dict, first: int, second: int) -> float | None:
    """Resolve a frozen pair for tests and CPU-side conversion (None = exempt)."""
    pair = sorted((int(first), int(second)))
    if first == second or pair in policy['allowed_pairs']:
        return None
    for a, b, limit in policy['distance_overrides']:
        if pair == [a, b]:
            return float(limit)
    return float(policy['safety_distance'])
