"""Task-level retreat skill with the same pose-search contract as approach."""
from contextlib import contextmanager
from time import perf_counter

import numpy as np
from scipy.spatial.transform import Rotation

from skills.atomic_action.motion.common.interaction import planning_failed_without_motion, pose_request
from skills.atomic_action.motion.common.utils.validation import validate_move_request
from demo.interaction.command_converter import _deep_merge
from planning import candidate_pose, search_distances
from skills.atomic_skill.pose_precheck import ordered_distances, permits_detour


@contextmanager
def retreat_contact_policy(checker, *, linear):
    previous = checker.allow_gripper_environment_contact
    checker.allow_gripper_environment_contact = linear
    try:
        yield
    finally:
        checker.allow_gripper_environment_contact = previous


def prepare_handle_retreat(kin, checker, start, grasp_pose, offset, resources, *, deadline=None):
    """Search the released scene with the normal linear and joint motion planners."""
    from skills.atomic_action.motion.common.action import _MoveExecutor
    from demo.interaction.requests import apply_global_motion_timing
    from kinematics import IKError
    from planning.common.errors import PlanningError
    from planning.trajectory.time_parameterization import prepare_continuous_trajectory

    backend = checker.backend
    engine = _MoveExecutor(robot_runtime=backend, kinematics=kin, collision_checker=checker)
    axis = grasp_pose[:3, :3] @ RetreatSkill._axis_vector(offset)
    pose = kin.forward(start)
    origin = np.eye(4)
    origin[:3, :3], origin[:3, 3] = pose['rotation_matrix'], pose['position']
    defaults = resources.scene['move_defaults']
    base = validate_move_request(apply_global_motion_timing(resources,
                                 _deep_merge(defaults, {'target': pose_request(origin)})))
    limit = perf_counter() + min(base['planning']['planning_time'], base['constraints']['timeout'])
    deadline = limit if deadline is None else min(deadline, limit)
    distances = search_distances({}, minimum=RetreatSkill.MIN_DISTANCE, maximum=RetreatSkill.MAX_DISTANCE,
                                 step=RetreatSkill.STEP, label='retreat')
    failures = []
    for linear in ([True, False] if permits_detour(base, {}) else [True]):
        path_type = 'linear' if linear else 'joint'
        with retreat_contact_policy(checker, linear=linear):
            for distance in distances:
                remaining = deadline - perf_counter()
                if remaining < .1:
                    raise PlanningError('Retreat search timed out', code='PLANNING_TIMEOUT', details=failures)
                goal = RetreatSkill.candidate_pose(origin, axis, distance)
                request = _deep_merge(base, {
                    'target': pose_request(goal),
                    'motion': dict(phase='retreat', path_type=path_type, path_constraint='hard' if linear else 'soft'),
                    'planning': dict(planning_time=remaining, mode='direct' if linear else 'collision_free',
                                     allow_replan=not linear),
                    'constraints': dict(avoid_collision=True, keep_end_effector_orientation=linear,
                                        timeout=remaining, safety_distance=max(.003, base['constraints']['safety_distance'])),
                    'strategy_params': {'linear_ik_backtrack_budget': 6},
                })
                context = backend.get_context(request)
                try:
                    path = engine.strategies[path_type + '_move'].build_path_request(request, context)
                    traj = engine._plan_with_fallback(request, context, {}, path)
                    timed = prepare_continuous_trajectory(traj, request, collision_checker=checker,
                                                          timestep=backend.model.opt.timestep, kinematics=kin)
                    hit = checker.check_path(np.vstack([start, timed['time_parameterized_waypoints']]),
                                             resolution=.01, safety_distance=request['constraints']['safety_distance'])
                    if hit.in_collision:
                        raise PlanningError('Retreat failed execution path collision validation', details=hit.contacts)
                except (IKError, PlanningError) as exc:
                    failures.append(dict(distance_m=float(distance), path_type=path_type,
                                         reason=str(exc), details=getattr(exc, 'details', None)))
                    continue
                timed.setdefault('diagnostics', {})['retreat_distance_m'] = float(distance)
                return request, timed
    raise PlanningError('No connected retreat from the released handle', details=failures)


class RetreatSkill:
    MIN_DISTANCE = 0.03
    MAX_DISTANCE = 0.08
    STEP = 0.01
    DEFAULT_AXIS = "-z"

    @staticmethod
    def candidate_pose(transform, axis_world, distance):
        """Generate the reverse-derived pose used by retreat and pick."""
        return candidate_pose(transform, axis_world, distance)

    def __init__(self, executor):
        self.executor = executor

    @staticmethod
    def _axis_vector(axis):
        if axis is None:
            axis = RetreatSkill.DEFAULT_AXIS
        if isinstance(axis, str):
            value = axis.strip().lower()
            value = {"x": "+x", "y": "+y", "z": "+z"}.get(value, value)
            if value not in {"+x", "-x", "+y", "-y", "+z", "-z"}:
                raise ValueError("pose_axis must be one of +x, -x, +y, -y, +z, -z")
            vector = np.zeros(3, dtype=float)
            vector["xyz".index(value[1])] = 1.0 if value[0] == "+" else -1.0
            return vector
        vector = np.asarray(axis, dtype=float)
        if vector.shape != (3,) or not np.all(np.isfinite(vector)):
            raise ValueError("pose_axis must be a finite 3-vector or a signed axis name")
        norm = float(np.linalg.norm(vector))
        if norm <= 1e-9:
            raise ValueError("pose_axis must be non-zero")
        return vector / norm

    @staticmethod
    def _pose_rotation(pose):
        if "quaternion_xyzw" in pose:
            quaternion = pose["quaternion_xyzw"]
        elif "orientation" in pose:
            orientation = pose["orientation"]
            quaternion = [orientation[key] for key in "xyzw"] if isinstance(orientation, dict) else orientation
        elif "rpy" in pose:
            rpy = np.asarray(pose["rpy"], dtype=float)
            if rpy.shape != (3,) or not np.all(np.isfinite(rpy)):
                raise ValueError("target_pose.rpy must be a finite 3-vector")
            return Rotation.from_euler("xyz", rpy).as_matrix()
        else:
            return np.eye(3)
        quaternion = np.asarray(quaternion, dtype=float)
        if quaternion.shape != (4,) or not np.all(np.isfinite(quaternion)):
            raise ValueError("target_pose orientation must be a finite 4-vector")
        return Rotation.from_quat(quaternion).as_matrix()

    @staticmethod
    def _search_parameters(params):
        distances = search_distances(params, minimum=RetreatSkill.MIN_DISTANCE,
                                     maximum=RetreatSkill.MAX_DISTANCE,
                                     step=RetreatSkill.STEP, label='retreat')
        return float(distances[-1]), float(distances[0]), float(distances[0] - distances[1]) if len(distances) > 1 else RetreatSkill.STEP

    def _fail(self, code, message):
        fail = getattr(self.executor, "_fail", None)
        return fail(code, message) if callable(fail) else False

    def execute(self, params=None, *, release_first=False):
        started = perf_counter()
        e = self.executor
        params = e.params if params is None else params
        if not isinstance(params, dict):
            return self._fail("INVALID_RETREAT_REQUEST", "retreat parameters must be an object")
        if release_first and not e._release():
            return False
        try:
            measured = e.backend.get_end_effector_pose()
            position = np.asarray(measured["position"], dtype=float)
            rotation = np.asarray(measured["rotation_matrix"], dtype=float)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            return self._fail("INVALID_RETREAT_REQUEST", f"current end-effector pose unavailable: {exc}")
        if position.shape != (3,) or not np.all(np.isfinite(position)):
            return self._fail("INVALID_RETREAT_REQUEST", "current end-effector position must be a finite 3-vector")
        if rotation.shape != (3, 3) or not np.all(np.isfinite(rotation)):
            return self._fail("INVALID_RETREAT_REQUEST", "current end-effector rotation must be a finite 3x3 matrix")
        try:
            minimum, maximum, step = self._search_parameters(params)
            reference_rotation = np.asarray(params.get('reference_rotation_world', rotation), dtype=float)
            if reference_rotation.shape != (3, 3) or not np.all(np.isfinite(reference_rotation)):
                raise ValueError('reference_rotation_world must be a finite 3x3 matrix')
            offset = params.get("grasp_offset_local")
            if 'pose_axis' in params or 'direction' in params:
                local_axis = self._axis_vector(params.get('pose_axis', params.get('direction')))
            elif offset is not None:
                offset = np.asarray(offset, dtype=float)
                if offset.shape != (3,) or not np.all(np.isfinite(offset)):
                    raise ValueError("grasp_offset_local must be a finite 3-vector")
                norm = float(np.linalg.norm(offset))
                if norm <= 1e-9:
                    raise ValueError("grasp_offset_local must be non-zero")
                local_axis = offset / norm
            else:
                local_axis = self._axis_vector(params.get("direction"))
            # candidate_pose subtracts the approach axis. The actual withdrawal
            # direction is its negative, expressed in the original interaction frame.
            axis = reference_rotation @ local_axis
        except (TypeError, ValueError) as exc:
            return self._fail("INVALID_RETREAT_REQUEST", str(exc))

        def transform_for(distance):
            return self.candidate_pose(
                np.block([[rotation, position[:, None]],
                          [np.zeros((1, 3)), np.ones((1, 1))]]), axis, distance
            )

        base = _deep_merge(e.resources.scene.get('move_defaults', {}),
                           e.params.get('move_request', params.get('request', {})))
        specified_clearance = base.get('constraints', {}).get('safety_distance')
        base['target'] = pose_request(transform_for(minimum))
        try:
            base = validate_move_request(base)
        except ValueError as exc:
            return self._fail('INVALID_RETREAT_REQUEST', str(exc))
        clearance = max(.003, base['constraints']['safety_distance']) if specified_clearance is not None else .003
        deadline = started + base['constraints']['timeout']
        before_search = getattr(e.backend, 'physics_steps', 0)
        distances = list(search_distances(params, minimum=minimum, maximum=maximum, step=step, label='retreat'))
        preferred = params.get('_preferred_distance_m')
        if preferred is not None:
            distances.sort(key=lambda distance: abs(distance - preferred) >= 1e-8)
        supports_batch = getattr(getattr(e, 'execute_motion', None), 'uses_curobo', None)
        batch = len(distances) > 1 and callable(supports_batch) and supports_batch(e.params)

        def move(candidates, detour):
            now = perf_counter()
            remaining = deadline - now
            planning_remaining = min(remaining, started + base['planning']['planning_time'] - now)
            if planning_remaining < .1:
                self._fail('PLANNING_TIMEOUT', 'Retreat exhausted its shared search timeout')
                e.phases[-1]['error'].update(failed_stage='planning', recoverable=False)
                return False
            transforms = [transform_for(distance) for distance in candidates]
            origin = transforms[0][:3, 3]
            if detour:
                strategy = ({'pose_target_candidates_world': [pose_request(t) for t in transforms[1:]]}
                            if len(candidates) > 1 else {})
                batch_key = 'pose_target_batch'
            else:
                strategy = {'linear_ik_backtrack_budget': 6}
                if len(candidates) > 1:
                    strategy['linear_target_offsets_world'] = [(t[:3, 3] - origin).tolist() for t in transforms[1:]]
                batch_key = 'linear_target_batch'
            override = {
                'motion': {'phase': 'retreat', 'path_type': 'joint' if detour else 'linear',
                           'path_constraint': 'soft' if detour else 'hard'},
                'planning': {'mode': 'collision_free' if detour else 'direct', 'allow_replan': detour,
                             'planning_time': planning_remaining},
                'constraints': {'safety_distance': clearance,
                                'timeout': remaining, 'keep_end_effector_orientation': not detour},
                'strategy_params': strategy,
            }
            label = 'batch' if len(candidates) > 1 else f'{round(candidates[0] * 1000)}mm'
            name = f"retreat_{'detour_' if detour else ''}{label}"
            # A free-space detour cannot inherit the straight withdrawal's
            # allowance for gripper contact with the environment.
            checker = e.checker
            previous_allowance = getattr(checker, 'allow_gripper_environment_contact', None)
            try:
                if detour and previous_allowance is not None:
                    checker.allow_gripper_environment_contact = False
                moved = e._move(name, position=origin, rotation=rotation, linear=not detour,
                                contact=not detour, override=override)
            finally:
                if detour and previous_allowance is not None:
                    checker.allow_gripper_environment_contact = previous_allowance
            if moved:
                selected = 0
                if len(candidates) > 1:
                    selected = e.phases[-1]['trajectory']['diagnostics'][batch_key]['selected_index']
                e.successful_distance_m = float(candidates[selected])
                return True
            if planning_failed_without_motion(e.phases[-1], e.backend, before_search):
                return None
            return False

        allow_detour = permits_detour(base, params)
        for detour in ([False, True] if allow_detour else [False]):
            # Relative pull/push converts grasp-frame targets to TCP poses individually.
            if batch and (not detour or getattr(e, 'batch_world_approach', False)):
                result = move(distances, detour)
                if result is not None:
                    return result
            else:
                for distance in ordered_distances(e, distances, transform_for, preferred=preferred):
                    result = move([distance], detour)
                    if result is not None:
                        return result
        return False
