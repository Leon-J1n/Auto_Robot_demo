"""Validate grasp geometry and the path to the fixed contact pose."""
from copy import deepcopy

import numpy as np


def validate_depth_candidate(resolved, candidate, joints, kin, checker, seed, safety_distance):
    """Check static open geometry first, then the grasp-axis contact path."""
    from skills.atomic_action.motion.common.interaction import pose_request
    from skills.atomic_action.motion.common.utils.validation import validate_move_request
    from planning import PickContactPlanner
    from demo.interaction.table_clearance import table_floor, validate_grasp_geometry

    goal = np.asarray(candidate['world_from_control'], dtype=float)
    grasp = np.asarray(candidate['world_from_grasp'], dtype=float)
    if resolved.get('visual_estimate', {}).get('grasp_type') == 'handle':
        hit = checker.check(joints, safety_distance=safety_distance, gripper_width=checker.backend.gripper_controller.maximum_width)
        geometry = {'success': not hit.in_collision,
                    'reason': 'grasp_geometry_collision' if hit.in_collision else 'static_geometry_valid',
                    'contacts': list(hit.contacts), 'validation_mode': 'static_open_geometry'}
    else:
        floor_z = table_floor(checker.backend, grasp[:3, 3])
        geometry = validate_grasp_geometry(checker, joints, floor_z, safety_distance=safety_distance)
    if not geometry['success']:
        return geometry
    base = deepcopy(resolved.get('depth_search_move_defaults') or {})
    base['target'] = pose_request(goal)
    base.setdefault('constraints', {}).update(avoid_collision=True, safety_distance=safety_distance)
    base = validate_move_request(base)
    planner = PickContactPlanner(kinematics=kin, collision_checker=checker,
                                 joint_limits=checker.backend.joint_limits)
    planned, rejected = planner.plan(
        base, {'joints': np.asarray(seed)}, goal=goal, direction=grasp[:3, 2],
        requested_path='joint', distances=(.10, .07, .04, .03, .02), pose_request=pose_request)
    if planned is None:
        return {'success': False, 'reason': 'contact_planning', 'rejected': rejected}
    return {**geometry, 'contact_preflight': {'distance_m': planned['distance'], 'rejected': rejected}}
