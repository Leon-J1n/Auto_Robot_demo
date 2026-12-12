"""Approach, grasp, push the handle, then retreat."""
from contextlib import contextmanager
from functools import partial
from copy import copy, deepcopy
from time import perf_counter

import mujoco
import numpy as np

from skills.atomic_skill.retreat import prepare_handle_retreat
from collision.support_motion import released_handle_scene
from skills.atomic_action.motion.common.interaction import pose_request
from skills.atomic_action.motion.common.strategies import CircularMove, LinearMove
from skills.atomic_action.motion.common.utils.validation import validate_move_request
from demo.interaction.command_converter import _deep_merge
from demo.interaction.requests import apply_global_motion_timing, arc_endpoint, body_name, hinge_arc_geometry, relative_tool_motion
from scipy.spatial.transform import Rotation
from kinematics import IKError
from execution.config import joint_goal_tolerance
from planning.common.errors import PlanningError
from planning.planners.direct_planner import DirectPlanner
from planning.planners.collision_free_planner import CollisionFreePlanner
from planning.trajectory.time_parameterization import cartesian_linear_geometry, prepare_continuous_trajectory


class Close:
    """Plan the approach, contact and manipulation before moving."""

    operation = 'push'

    def __init__(self, command):
        params = command['parameters']
        target = params['target']
        pick = {'target': target, 'link': params['link']}
        if 'hold_force' in params:
            pick['hold_force'] = params['hold_force']
        self.motion_parameters = {key: params[key] for key in ('distance', 'direction', 'angle_deg', 'request') if key in params}
        if ('distance' in params) == ('angle_deg' in params):
            raise ValueError(f"{type(self).__name__} requires exactly one of distance or angle_deg")
        approach = {'target': target}
        if 'angle_deg' in params:
            approach['link'] = self.motion_parameters['link'] = params['link']
        self.steps = [
            {**command, 'command_id': f"{command['command_id']}.{skill}",
             'skill_name': skill, 'parameters': parameters}
            for skill, parameters in (
                ('approach', approach), ('pick', pick),
                (self.operation, self.motion_parameters), ('retreat', {'target': target}))
        ]

    def plan(self, executor, command, state, *, progress_log=None):
        """Select one handle candidate only after the connected motion and post-release retreat pass."""
        self.segments = {}
        backend, kin, checker = executor.backend, executor.kinematics, executor.checker
        resolver = executor.resolver
        resolver.set_command_context(command['command_id'])
        resolved = resolver.resolve(self.steps[1]['parameters']['target'], executor.resources, state)
        handle = body_name(executor.resources, self.steps[1]['parameters'])
        planner = DirectPlanner(collision_checker=checker, joint_limits=kin.limits)
        rrt = CollisionFreePlanner(collision_checker=checker, joint_limits=kin.limits, kinematics=kin)
        defaults = executor.resources.scene['move_defaults']
        params = self.motion_parameters
        if 'angle_deg' in params:
            params = {**params, **hinge_arc_geometry(backend, handle)}
        stroke_type, motion = relative_tool_motion(backend, params, self.operation)
        if stroke_type == 'linear':
            local = np.asarray(backend.get_end_effector_pose()['rotation_matrix']).T @ motion['direction']

        candidate_number = 0
        attempt = ''

        def log(message):
            if progress_log is not None:
                print(message, file=progress_log, flush=True)

        @contextmanager
        def stage(label):
            prefix = f"Close|command={command['command_id']}|candidate={candidate_number}{attempt}|stage={label}"
            log(f"{prefix}|started")
            started = perf_counter()
            try:
                yield
            except (IKError, PlanningError) as exc:
                log(f"{prefix}|rejected={exc}|elapsed={perf_counter()-started:.3f}s")
                raise
            else:
                log(f"{prefix}|done|elapsed={perf_counter()-started:.3f}s")

        def segment(name, start, goal, path_type='joint', expected_endpoint=None, use_rrt=False):
            pose = kin.forward(start)
            rotation = Rotation.from_matrix(pose['rotation_matrix'])
            context = {'current_joint_state': start, 'current_pose': {
                **pose, 'quaternion_wxyz': rotation.as_quat()[[3, 0, 1, 2]]}}
            request = _deep_merge(defaults, self.motion_parameters.get('request', {}) if name == self.operation else {})
            request['motion'] = dict(path_type=path_type,
                                     path_constraint='soft' if path_type == 'joint' else 'hard',
                                     phase='approach' if name == 'approach' else 'contact')
            request['target'] = dict(type='joint', joint_positions=list(goal)) if path_type == 'joint' else pose_request(goal)
            if path_type == 'circular':
                request.setdefault('strategy_params', {}).update(motion)
            request.setdefault('constraints', {})['avoid_collision'] = True
            request = validate_move_request(apply_global_motion_timing(executor.resources, request))
            with stage(f'{name}.geometry'):
                if path_type == 'circular':
                    path = CircularMove(kinematics=kin).build_path_request(request, context)
                elif path_type == 'linear':
                    path = LinearMove(kinematics=kin, collision_checker=checker).build_path_request(request, context)
                else:
                    path = dict(path_type='joint', start=start, goal=goal, joint_waypoints=np.vstack([start, goal]))
                traj = (rrt if use_rrt else planner).plan(path, request, context)
            geometry = None
            if expected_endpoint is not None:
                with stage('pick.branch_check'):
                    geometry = cartesian_linear_geometry(traj['waypoints'], request, kin)
                    drift = np.max(np.abs(geometry[-1] - expected_endpoint))
                    if drift > .002:
                        raise PlanningError(f'Pick endpoint differs from push start by {drift:.6f} rad',
                                            details={'joint_error_rad': float(drift), 'limit_rad': .002})
            with stage(f'{name}.timing_and_validation'):
                timed = prepare_continuous_trajectory(traj, request, collision_checker=checker,
                    timestep=backend.model.opt.timestep, kinematics=kin, linear_geometry=geometry)
            with stage(f'{name}.execution_path_check'):
                check_execution_path(checker, name, start, timed['time_parameterized_waypoints'], request)
            return request, timed

        strokes = {}
        approaches = {}
        invalid_approaches = {}
        invalid_strokes = {}
        clearance = defaults['constraints']['safety_distance']

        def pregrasp_candidates(q, candidate, goal, failures):
            # Test continuity from each pregrasp to the already planned push
            # start before spending time on the approach trajectory. The full
            # planner may select a different coarse IK endpoint, so retain
            # uncertain branches as fallbacks.
            deferred = []
            probe_request = {**defaults, 'target': pose_request(goal)}
            for distance in (.08, .07, .06, .05, .04, .03):
                pre = goal.copy()
                offset = np.asarray(resolved['control_from_grasp'])[:3, 3]
                pre[:3, 3] -= distance * (goal[:3, :3] @ (offset / np.linalg.norm(offset))
                                          if np.linalg.norm(offset) > 1e-9 else np.asarray(candidate['world_from_grasp'])[:3, 2])
                try:
                    solutions = kin.solve_all({'position': pre[:3, 3], 'rotation_matrix': pre[:3, :3]},
                                              seed=q, max_solutions=8).solutions
                except IKError as exc:
                    failures.append(rejection('approach', exc))
                    continue
                solutions = sorted(solutions, key=lambda pre: np.max(np.abs(np.asarray(pre) - q)))
                for branch, pre_q in enumerate(solutions, 1):
                    hit = checker.check(pre_q, safety_distance=clearance)
                    if hit.in_collision:
                        failures.append(dict(phase='approach', reason='pregrasp_collision', contacts=hit.contacts))
                        continue
                    with stage(f'pick.continuity_probe.{distance:.2f}.{branch}'):
                        try:
                            probe = cartesian_linear_geometry([pre_q, q], probe_request, kin)
                            connected = np.max(np.abs(probe[-1] - q)) <= .002
                        except (IKError, PlanningError):
                            connected = False
                    if connected:
                        yield distance, branch, pre_q
                    else:
                        deferred.append((distance, branch, pre_q))
            yield from deferred

        def validate(q, candidate, *, method):
            nonlocal candidate_number, attempt
            candidate_number += 1
            attempt = f'|pick_method={method}'
            goal = np.asarray(candidate['world_from_control'])
            key = (goal.tobytes(), tuple(q))
            if key in invalid_strokes:
                return invalid_strokes[key]
            if key not in strokes:
                destination = goal.copy()
                if stroke_type == 'circular':
                    destination[:3, 3], destination[:3, :3] = arc_endpoint(goal[:3, 3], goal[:3, :3], motion)
                else:
                    destination[:3, 3] += (goal[:3, :3] @ local) * motion['distance']
                try:
                    with predicted_grasp(checker, handle, q):
                        strokes[key] = segment(self.operation, q, destination, path_type=stroke_type)
                        if getattr(checker, 'sliding_support', None) is not None:
                            profile = dict(checker.support_profile)
                            strokes[key][1]['diagnostics']['sliding_support_profile'] = profile
                            log(f"Close|candidate={candidate_number}|push_collision={profile}")
                except (IKError, PlanningError) as exc:
                    invalid_strokes[key] = rejection(self.operation, exc)
                    return invalid_strokes[key]

            def finish(segments, **evidence):
                end_q = strokes[key][1]['time_parameterized_waypoints'][-1]
                try:
                    with stage('retreat.search'), released_handle_scene(checker, handle, q, end_q):
                        retreat_pose = goal.copy()
                        if stroke_type == 'circular':
                            retreat_pose[:3, :3] = kin.forward(end_q)['rotation_matrix']
                        retreat = prepare_handle_retreat(kin, checker, end_q, retreat_pose,
                            np.asarray(resolved['control_from_grasp'])[:3, 3], executor.resources)
                except (IKError, PlanningError) as exc:
                    invalid_strokes[key] = rejection('retreat', exc)
                    return invalid_strokes[key]
                self.segments = {**segments, self.operation: strokes[key], 'retreat': retreat}
                return dict(success=True, validated_phases=list(self.segments), pick_path_method=method,
                            retreat_distance_m=retreat[1]['diagnostics']['retreat_distance_m'], **evidence)

            def plan_pick(start):
                with contact_target(backend, handle, self.steps[1]['parameters']['target']):
                    if method == 'linear':
                        pick = segment('pick', start, goal, path_type='linear', expected_endpoint=q)
                    else:
                        pick = segment('pick', start, q, use_rrt=method == 'rrt')
                    references = np.asarray(pick[1]['time_parameterized_waypoints'])
                    if np.max(np.abs(references[-1] - q)) > .002:
                        raise PlanningError('Pick endpoint differs from planned handle configuration')
                return pick

            if method != 'linear':
                try:
                    pick = plan_pick(state['joints'])
                except (IKError, PlanningError) as exc:
                    return rejection('pick', exc)
                return finish({'pick': pick}, approach_skipped=True)

            failures = []
            for distance, branch, pre_q in pregrasp_candidates(q, candidate, goal, failures):
                attempt = f'|distance_m={distance}|branch={branch}|pick_method={method}'
                pre_key = tuple(pre_q)
                if pre_key in invalid_approaches:
                    failures.append(invalid_approaches[pre_key])
                    continue
                phase = 'approach'
                try:
                    if pre_key not in approaches:
                        approaches[pre_key] = segment('approach', state['joints'], pre_q)
                    phase = 'pick'
                    pick = plan_pick(pre_q)
                except (IKError, PlanningError) as exc:
                    failure = rejection(phase, exc)
                    failures.append(failure)
                    if phase == 'approach':
                        invalid_approaches[pre_key] = failure
                    continue
                return finish({'approach': approaches[pre_key], 'pick': pick}, approach_distance_m=distance)
            return dict(success=False, reason='no_connected_contact_path', attempts=failures)

        passes = tuple(partial(validate, method=method) for method in ('linear', 'joint', 'rrt', 'joint', 'rrt'))
        self.resolved = resolver.select(resolved, kin, checker, state['joints'], prefer_direct=False,
                                        candidate_passes=passes, candidate_bands=(None, False, False, True, True),
                                        safety_distance=clearance)
        resolver.remember_selection(self.resolved)

    def run_segment(self, name, executor, action, live_request=None):
        request, timed = self.segments[name]
        backend = executor.backend
        refs = np.asarray(timed['time_parameterized_waypoints'])
        actual = backend.get_joint_positions()
        drift = np.max(np.abs(actual - refs[0]))
        if not drift < joint_goal_tolerance():
            if name != self.operation or live_request is None or drift > .035:
                raise PlanningError(f"{type(self).__name__} segment start differs from the measured joints")
            # Finger closure can deflect the arm. Track the same straight line
            # from the measured contact and verify it stays on the planned branch.
            request = validate_move_request(live_request)
            context = backend.get_context(request)
            kin, checker = executor.kinematics, executor.checker
            strategy = (CircularMove(kinematics=kin) if request['motion']['path_type'] == 'circular'
                        else LinearMove(kinematics=kin, collision_checker=checker))
            path = strategy.build_path_request(request, context)
            planner = DirectPlanner(collision_checker=checker, joint_limits=kin.limits)
            timed = prepare_continuous_trajectory(planner.plan(path, request, context), request,
                collision_checker=checker, timestep=backend.model.opt.timestep, kinematics=kin)
            updated = np.asarray(timed['time_parameterized_waypoints'])
            # Linear reference samples are equally spaced in Cartesian progress.
            progress = np.linspace(0., 1., len(updated))
            original = np.column_stack([np.interp(progress, np.linspace(0., 1., len(refs)), column)
                                        for column in refs.T])
            if np.max(np.abs(updated - original)) > .10:
                raise PlanningError('Measured handle motion would leave the planned joint branch')
            refs = updated
            timed['diagnostics']['grasp_start_adjustment_rad'] = float(drift)
        if live_request is not None and name == self.operation:
            request = dict(request, stroke=live_request['stroke'])
            expected = live_request['target']
            pose = executor.kinematics.forward(refs[-1])
            delta = np.asarray(pose['position']) - [expected['position'][k] for k in 'xyz']
            orientation = Rotation.from_quat([expected['orientation'][k] for k in 'xyzw'])
            angle = (orientation.inv() * Rotation.from_matrix(pose['rotation_matrix'])).magnitude()
            if (np.linalg.norm(delta) > request['constraints']['position_tolerance'] or
                    angle > np.deg2rad(request['constraints']['orientation_tolerance'])):
                raise PlanningError(f"{self.operation} target changed after grasp")
        check_execution_path(executor.checker, name, actual, refs, request)
        result = action._execute_trajectory(timed, request, backend.get_context(request))
        error = result.get('grasp_error')
        return dict(success=not error, status='error' if error else 'completed', execution_result=result,
                    trajectory=timed, error=error, selection={'source': f"{type(self).__name__.lower()}_joint_plan"})


    @property
    def push(self):
        return self.motion_parameters


def check_execution_path(checker, name, start, references, request):
    proxy = getattr(checker, 'planning_proxy', None)
    check = proxy.check_straight_execution_path if name == 'approach' and proxy is not None else checker.check_path
    hit = check(np.vstack([start, references]), resolution=.01,
                             safety_distance=request['constraints']['safety_distance'])
    if hit.in_collision:
        raise PlanningError(f"{name} trajectory failed execution path collision validation",
                            code='COLLISION_DETECTED', details=hit.contacts)


def rejection(phase, exc):
    return dict(success=False, phase=phase, reason=str(exc), details=getattr(exc, 'details', None))


@contextmanager
def contact_target(backend, handle, object_id):
    previous = backend.contact_target, backend.contact_target_object_id
    backend.contact_target, backend.contact_target_object_id = handle, object_id
    try:
        yield
    finally:
        backend.contact_target, backend.contact_target_object_id = previous


@contextmanager
def predicted_grasp(checker, handle, joints):
    """Anchor the drawer prediction at the candidate grasp on scratch physics data."""
    live = checker.backend
    preview = copy(live)
    preview.data = deepcopy(live.data)
    preview.data.qpos[live.qpos_indices] = joints
    mujoco.mj_forward(preview.model, preview.data)
    preview.gripper_controller = copy(live.gripper_controller)
    preview.gripper_controller.held_name = handle
    preview.contact_target = preview.contact_target_object_id = None
    checker.backend = preview
    try:
        with checker.sliding_support_scope():
            yield
    finally:
        checker.backend = live
        checker._query_cache.clear()
        checker._pair_key = None


def expand_close_tasks(commands):
    from . import expand_handle_tasks
    return expand_handle_tasks(commands, task_types={'Close': Close})
