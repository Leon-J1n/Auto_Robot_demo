"""Validate consecutive pickup, carried transfer, placement and release motions."""
from collections import OrderedDict
from contextlib import contextmanager
from copy import copy, deepcopy
from time import perf_counter

import mujoco
import numpy as np
from scipy.spatial.transform import Rotation

from skills.atomic_action.motion.common.action import _MoveExecutor
from skills.atomic_action.motion.common.interaction import pose_request
from skills.atomic_action.motion.common.utils.validation import validate_move_request
from skills.atomic_skill.approach import ApproachSkill
from skills.atomic_skill.retreat import prepare_handle_retreat
from demo.interaction.carrying_safety import put_payload_contacts, split_carrying_safety
from demo.interaction.command_converter import _deep_merge
from demo.interaction.table_clearance import set_static_gripper_width
from kinematics import IKError
from planning import PlanningError, search_distances
from planning.trajectory.time_parameterization import prepare_continuous_trajectory

from planning.constraints.carry_tilt import CarryTilt
from .PickUp import PickUp
from .PlaceOn import PlaceOn


@contextmanager
def _measure(record, stage):
    started = perf_counter()
    try:
        yield
    finally:
        if record is not None:
            times = record['timing_s']
            times[stage] = times.get(stage, 0.) + perf_counter() - started


def _placement_candidates(destination):
    from demo.interaction.drawer_placement import nearby_release_points
    points = (nearby_release_points(destination) if destination.get('visual_estimate', {}).get('drawer_opening')
              else [destination])
    return [candidate for point in points for candidate in point['candidates']]


def _reachable_candidates(kin, candidates, phase, target):
    outside = getattr(getattr(kin, 'robot', None), 'outside_workspace', None)
    if not callable(outside) or not candidates:
        return candidates
    tolerance = kin.ik_validation
    possible = [candidate for candidate in candidates if not outside(
        np.asarray(candidate['world_from_control']), position_tolerance_m=tolerance['position_tolerance_m'],
        orientation_tolerance_rad=tolerance['orientation_tolerance_rad'])]
    if not possible:
        raise PlanningError(f'{phase}: all {len(candidates)} target poses are outside the arm workspace',
                            code='TARGET_POSE_UNREACHABLE', details=dict(
                                phase=phase, target_id=target, candidate_count=len(candidates)))
    return possible


class PickAndPlace:
    def __init__(self, command):
        params = command['parameters']
        self.pickup = PickUp({**command, 'parameters': params['PickUp']})
        self.place = PlaceOn({**command, 'command_id': f"{command['command_id']}.place",
                              'parameters': params['PlaceOn']})
        self.steps = self.pickup.steps + self.place.steps
        self.step_indices = {step['command_id']: i for i, step in enumerate(self.steps)}
        self.segments = {}
        self.preview_proxy = None
        self.geometry = OrderedDict()

    def plan(self, executor, command, state, *, placement_search=None):
        """Select one connected pickup and placement before publishing any trajectory."""
        self.segments.clear()
        self.geometry.clear()
        resolver = executor.resolver
        step = command['command_id']
        resolver.set_command_context(step)
        pick = resolver.resolve(self.pickup.steps[0]['parameters']['target'], executor.resources, state)
        pick = dict(pick, candidates=_reachable_candidates(executor.kinematics, pick['candidates'],
                                                            'pick.endpoint', pick['target_id']))
        put = self.place.steps[1]
        resolver.set_command_context(put['command_id'])
        try:
            destination = resolver.resolve(put['parameters']['target'], executor.resources, state, preflight=True)
        finally:
            resolver.set_command_context(step)
        places = _reachable_candidates(executor.kinematics, _placement_candidates(destination),
                                       'put.endpoint', destination['target_id'])
        scene = _TransferScene(self, executor)
        scene.placement_search = placement_search if placement_search is not None else []
        rejected_lifts = {}
        last_failure = None

        def validate(q, candidate):
            nonlocal last_failure
            goal = np.asarray(candidate['world_from_control'])
            axis = goal[:3, :3] @ ApproachSkill._axis_vector(np.asarray(pick['control_from_grasp'])[:3, 3])
            last_failure = dict(success=False, phase='approach', reason='No reachable pregrasp configuration')
            for distance, pre_q, linear in scene.pickup_candidates(goal, axis, q):
                if perf_counter() >= scene.deadline:
                    raise PlanningError('PickAndPlace search timed out', code='PLANNING_TIMEOUT',
                                        details=last_failure)
                scene.reset()
                scene.segments.clear()
                try:
                    scene.advance(scene.motion('approach', pre_q, linear=False))
                    scene.backend.contact_target = pick['target_name']
                    scene.backend.contact_target_object_id = pick['target_id']
                    endpoint = scene.motion('pick', goal if linear else q, linear=linear)
                    if np.max(np.abs(np.asarray(endpoint) - q)) > .002:
                        raise PlanningError('Pick endpoint differs from the selected grasp branch')
                    scene.advance(endpoint)
                    scene.attach(pick['target_name'], self.pickup.steps[1]['parameters'])
                    scene.lift(self.pickup.distance)
                    lift_key = (scene.backend.get_joint_positions().tobytes(),
                                scene.controller.relative_pose.tobytes())
                    if lift_key in rejected_lifts:
                        return rejected_lifts[lift_key]
                    try:
                        place, offset = scene.transfer(destination, places)
                    except (IKError, PlanningError) as exc:
                        last_failure = dict(success=False, phase=scene.phase, reason=str(exc),
                                            details=getattr(exc, 'details', None))
                        if perf_counter() >= scene.deadline:
                            raise PlanningError('PickAndPlace search timed out', code='PLANNING_TIMEOUT',
                                                details=last_failure) from exc
                        rejected_lifts[lift_key] = last_failure
                        return last_failure
                except (IKError, PlanningError) as exc:
                    if isinstance(exc, PlanningError) and exc.code == 'PLANNING_TIMEOUT':
                        raise
                    last_failure = dict(success=False, phase=scene.phase, reason=str(exc),
                                        details=getattr(exc, 'details', None))
                    continue
                self.place_resolution = {**destination, 'selected': place, 'joint_positions': scene.put_q.tolist()}
                self.distances = {'approach': float(distance), 'place.approach': offset,
                                  'retreat': scene.segments['retreat'][1]['diagnostics']['retreat_distance_m']}
                return dict(success=True, validated_phases=list(scene.segments), planning_s=dict(scene.timings),
                            pick_path_type='linear' if linear else 'joint', pregrasp_joints=pre_q.tolist())
            return last_failure

        self.pick_resolution = resolver.select(pick, executor.kinematics, executor.checker, state['joints'],
                                               safety_distance=scene.margin, prefer_direct=False,
                                               candidate_validator=validate)
        self.segments = dict(scene.segments)
        for request, _ in self.segments.values():
            request['constraints']['timeout'] = scene.defaults['constraints']['timeout']
        resolver.remember_selection(self.pick_resolution)

    def segment_name(self, step):
        return ('approach', 'pick', 'lift_up', 'place.approach', 'put', 'retreat')[self.step_indices[step]]

    def run_segment(self, phase, backend, action):
        request, timed = self.segments[phase]
        result = action._execute_trajectory(timed, request, backend.get_context(request))
        error = result.get('grasp_error')
        if error:
            error = dict(error, error_code='GRASP_FAILED', failed_stage='execution', recoverable=True)
        return dict(success=not error, status='error' if error else 'completed', error=error,
                    execution_result=result, trajectory=timed, selection={'source': 'pick_and_place_plan'})


class _TransferScene:
    """An isolated planning snapshot. Advancing joints also advances the attached free body."""
    def __init__(self, task, executor, deadline=None):
        self.kin, self.resources = executor.kinematics, executor.resources
        self.geometry, self.hits = task.geometry, []
        live = executor.backend
        self.backend = copy(live)
        self.backend.data = deepcopy(live.data)
        self.controller = self.backend.gripper_controller = copy(live.gripper_controller)
        self.controller.runtime, self.controller.data = self.backend, self.backend.data
        release_params = task.place.parameters.get('release_request', {}).get('strategy_params', {})
        self.release_width = float(release_params.get('open_width', self.controller.maximum_width))
        self.backend.approach_candidate_cost = None
        source = getattr(executor.checker, '_checker', executor.checker)
        self.checker = copy(source)
        self.checker.backend = self.backend
        self.checker.probe = mujoco.MjData(live.model)
        self.checker._query_cache = OrderedDict()
        self.checker._validated_paths = OrderedDict()
        self.checker._pair_key = None
        self.checker._lift_clearance_pairs = {}
        self.checker.allowed_target_names = set()
        self.checker.allowed_target_geom_ids = None
        self.checker.put_target_bodies = frozenset()
        self.checker.allow_gripper_environment_contact = False
        if getattr(source, 'planning_proxy', None) is not None:
            if task.preview_proxy is None:
                task.preview_proxy = source.planning_proxy.for_preview(self.checker)
            else:
                task.preview_proxy.checker = self.checker
            self.checker.planning_proxy = task.preview_proxy
            self.checker.clear_lift_clearance()
        self.engine = _MoveExecutor(robot_runtime=self.backend, kinematics=self.kin, collision_checker=self.checker)
        self.defaults = self.resources.scene['move_defaults']
        self.margin = self.defaults['constraints']['safety_distance']
        self.deadline = perf_counter() + min(self.defaults['constraints']['timeout'],
                                             self.defaults['planning']['planning_time'])
        if deadline is not None:
            self.deadline = min(deadline, self.deadline)
        self.segments = {}
        self.timings = {}
        self.initial_qpos = live.data.qpos.copy()
        self.initial_held = self.controller.held_name
        self.initial_relative_pose = self.controller.relative_pose
        self.initial_margin = source.carrying_safety_distance
        self.initial_support = set(source.support_geoms)
        self.phase = 'lookahead'

    def reset(self):
        self.backend.data.qpos[:] = self.initial_qpos
        mujoco.mj_forward(self.backend.model, self.backend.data)
        self.controller.held_name = self.initial_held
        self.controller.relative_pose = self.initial_relative_pose
        self.backend.contact_target = self.backend.contact_target_object_id = None
        self.checker.support_geoms = self.initial_support.copy()
        self.checker.carrying_safety_distance = self.initial_margin
        self.checker.clear_lift_clearance()

    def advance(self, q):
        b, c = self.backend, self.controller
        body = b.object_ids[c.held_name] if c.held_name else None
        if body is not None:
            relative = c._relative(body)
        b.data.qpos[b.qpos_indices] = q
        mujoco.mj_kinematics(b.model, b.data)
        if body is not None:
            base = c.base_id
            rotation = b.data.xmat[base].reshape(3, 3)
            address = b.model.jnt_qposadr[b.model.body_jntadr[body]]
            b.data.qpos[address:address+3] = b.data.xpos[base] + rotation @ relative[:3, 3]
            b.data.qpos[address+3:address+7] = Rotation.from_matrix(rotation @ relative[:3, :3]).as_quat()[[3, 0, 1, 2]]
            mujoco.mj_kinematics(b.model, b.data)

    def attach(self, name, params):
        body = self.backend.object_ids[name]
        model = self.backend.model
        if model.body_jntnum[body] != 1 or model.jnt_type[model.body_jntadr[body]] != mujoco.mjtJoint.mjJNT_FREE:
            raise PlanningError('PickAndPlace requires a movable payload')
        self.controller.held_name = name
        self.controller.relative_pose = self.controller._relative(body)
        self.backend.contact_target = self.backend.contact_target_object_id = None
        _, self.checker.carrying_safety_distance = split_carrying_safety(params.get('grasp_request', {}))
        mujoco.mj_forward(model, self.backend.data)
        self.checker.capture_support()

    def motion(self, phase, goal, *, linear, record=None):
        self.phase = phase
        remaining = self.deadline - perf_counter()
        if remaining < .1:
            raise PlanningError('PickAndPlace lookahead timed out', code='PLANNING_TIMEOUT', recoverable=True)
        started = perf_counter()
        path_type = 'linear' if linear else 'joint'
        target = pose_request(goal) if np.shape(goal) == (4, 4) else dict(type='joint', joint_positions=list(goal))
        request = validate_move_request(_deep_merge(self.defaults, dict(target=target,
            motion=dict(path_type=path_type, phase='approach' if phase in {'approach', 'place.approach'} else 'contact',
                        path_constraint='hard' if linear else 'soft'),
            constraints=dict(avoid_collision=True, keep_end_effector_orientation=linear, timeout=remaining),
            planning=dict(mode='direct' if linear else 'collision_free', allow_replan=not linear,
                          planning_time=remaining))))
        try:
            context = self.backend.get_context(request)
            def validate(trajectory):
                with _measure(record, 'trajectory_preparation_and_validation'):
                    timed = prepare_continuous_trajectory(trajectory, request, collision_checker=self.checker,
                                        timestep=self.backend.model.opt.timestep, kinematics=self.kin)
                if phase == 'place.approach':
                    with _measure(record, 'carry_tilt'):
                        CarryTilt(self.backend, context['current_joint_state']).check_approach(
                            timed['time_parameterized_waypoints'])
                    timed['monitor_carry_contact'] = True
                if phase == 'lift_up':
                    self.checker.validate_lift_path(timed, request)
                return timed

            key = (phase, linear, np.asarray(goal, dtype=float).tobytes())
            previous = self.geometry.get(key)
            timed = None
            if (previous is not None and np.max(np.abs(previous[0] - context['current_joint_state']))
                    <= (.002 if len(previous) > 1 else 1e-9)):
                points = previous.copy()
                points[0] = context['current_joint_state']
                try:
                    timed = validate({'waypoints': points, 'diagnostics': {}})
                except (IKError, PlanningError):
                    pass
                else:
                    self.hits.append(phase)
            if timed is None:
                with _measure(record, 'path_request'):
                    path = self.engine.strategies[path_type+'_move'].build_path_request(request, context)
                with _measure(record, 'path_search'):
                    traj = self.engine._plan_with_fallback(request, context, {}, path)
                timed = validate(traj)
                self.geometry[key] = np.array(traj['waypoints'], dtype=float)
            self.geometry.move_to_end(key)
            if len(self.geometry) > 32:
                self.geometry.popitem(last=False)
            self.segments[phase] = (request, timed)
            return timed['time_parameterized_waypoints'][-1]
        finally:
            elapsed = perf_counter() - started
            self.timings[phase] = self.timings.get(phase, 0.) + elapsed
            if record is not None:
                record['approach_s'] = elapsed

    def pickup_candidates(self, goal, axis, grasp_q):
        """Try unobstructed approaches first and keep blocked segments for detour planning."""
        fallback, detours = [], []
        distances = search_distances({}, minimum=ApproachSkill.MIN_DISTANCE,
                                     maximum=ApproachSkill.MAX_DISTANCE, step=ApproachSkill.STEP)
        for distance in distances:
            remaining = self.deadline - perf_counter()
            if remaining <= 0:
                raise PlanningError('Pregrasp search timed out', code='PLANNING_TIMEOUT')
            pre = ApproachSkill.candidate_pose(goal, axis, distance)
            try:
                branches = self.kin.solve_all(dict(position=pre[:3, 3], rotation_matrix=pre[:3, :3]),
                                              seed=grasp_q, timeout=min(2., remaining), max_solutions=8).solutions
            except IKError:
                continue
            for pre_q in sorted(branches, key=lambda joints: np.sum(np.abs(joints - grasp_q))):
                self.reset()
                if self.checker.check(pre_q, safety_distance=self.margin).in_collision:
                    continue
                if self.checker.check_path([self.backend.get_joint_positions(), pre_q],
                                           safety_distance=self.margin).in_collision:
                    detours.append((distance, pre_q))
                else:
                    fallback.append((distance, pre_q))
                    yield distance, pre_q, True
        for distance, pre_q in sorted(fallback, key=lambda item: np.sum(np.abs(item[1] - grasp_q))):
            yield distance, pre_q, False
        for linear in (True, False):
            for distance, pre_q in detours:
                yield distance, pre_q, linear

    def contact(self, phase, goal):
        try:
            end = self.motion(phase, goal, linear=True)
        except (IKError, PlanningError):
            end = self.motion(phase, goal, linear=False)
        self.advance(end)

    def lift(self, distance):
        pose = self.backend.get_end_effector_pose()
        goal = np.eye(4)
        goal[:3, :3], goal[:3, 3] = pose['rotation_matrix'], pose['position']
        goal[2, 3] += distance
        self.checker.capture_lift_clearance(self.margin)
        try:
            self.advance(self.motion('lift_up', goal, linear=True))
        finally:
            self.checker.clear_lift_clearance()
            self.checker.support_geoms = set()

    def transfer(self, destination, candidates):
        saved = self.backend.data.qpos.copy()
        name = self.controller.held_name
        distances = search_distances({}, minimum=ApproachSkill.MIN_DISTANCE, maximum=ApproachSkill.MAX_DISTANCE,
                                     step=ApproachSkill.STEP)
        calibration = np.asarray(destination['control_from_grasp'])
        offset = calibration[:3, 3]
        attempts = []
        for candidate in candidates:
            goal = np.asarray(candidate['world_from_control'])
            trace = dict(control_position=goal[:3, 3].tolist(), height_m=candidate.get('placement_height_offset_m'),
                         attempts=[], timing_s={})
            self.placement_search.append(trace)
            axis = goal[:3, :3] @ ApproachSkill._axis_vector(offset)
            # All approach distances for this release share the same put endpoint.
            self.backend.data.qpos[:] = saved
            mujoco.mj_forward(self.backend.model, self.backend.data)
            self.controller.held_name = name
            self.backend.contact_target = self.backend.contact_target_object_id = None
            self.phase = 'put.endpoint'
            remaining = self.deadline - perf_counter()
            if remaining <= 0:
                trace['endpoint_rejection'] = 'deadline'
                raise PlanningError('Placement lookahead timed out', code='PLANNING_TIMEOUT', details=attempts)
            try:
                with _measure(trace, 'endpoint_ik'):
                    branches = self.kin.solve_all(
                        dict(position=goal[:3, 3], rotation_matrix=goal[:3, :3]),
                        seed=self.backend.get_joint_positions(), timeout=min(2., remaining), max_solutions=8).solutions
            except IKError as exc:
                trace['endpoint_rejection'] = str(exc)
                attempts.append(dict(phase=self.phase, reason=str(exc)))
                continue
            with _measure(trace, 'endpoint_collision'), put_payload_contacts(self.checker, destination['target_id']):
                for branch in branches:
                    hit = self.checker.check(branch, safety_distance=self.margin)
                    if not hit.in_collision:
                        break
                else:
                    trace['endpoint_rejection'] = 'collision' if len(branches) else 'no_ik_solution'
                    attempts.append(dict(phase=self.phase, height_m=candidate.get('placement_height_offset_m'),
                                         contacts=hit.contacts if len(branches) else []))
                    continue
            for distance in distances:
                self.backend.data.qpos[:] = saved
                mujoco.mj_forward(self.backend.model, self.backend.data)
                self.controller.held_name = name
                self.backend.contact_target = self.backend.contact_target_object_id = None
                try:
                    record = dict(distance_m=float(distance), timing_s={})
                    trace['attempts'].append(record)
                    pre = ApproachSkill.candidate_pose(goal, axis, distance)
                    self.advance(self.motion('place.approach', pre, linear=False, record=record))
                    with _measure(record, 'put_and_retreat'):
                        self.put_and_retreat(candidate, destination)
                    record['accepted'] = True
                    return candidate, float(distance)
                except (IKError, PlanningError) as exc:
                    record.update(accepted=False, failed_phase=self.phase, reason=str(exc))
                    attempts.append(dict(phase=self.phase, distance_m=float(distance), reason=str(exc),
                                         details=getattr(exc, 'details', None)))
                    if perf_counter() >= self.deadline:
                        raise PlanningError('Placement lookahead timed out', code='PLANNING_TIMEOUT', details=attempts) from exc
        raise PlanningError('No connected approach, put and retreat', details=attempts)

    def put_and_retreat(self, candidate, destination):
        with put_payload_contacts(self.checker, destination['target_id']):
            self.contact('put', np.asarray(candidate['world_from_control']))
        self.release_and_retreat(candidate, destination)

    def release_and_retreat(self, candidate, destination):
        self.phase = 'retreat'
        self.put_q = self.backend.get_joint_positions().copy()
        self.controller.held_name = None
        self.backend.contact_target = self.backend.contact_target_object_id = None
        self.checker.support_geoms = set()
        set_static_gripper_width(self.backend.model, self.backend.data, self.release_width,
                                 self.controller.maximum_width)
        mujoco.mj_forward(self.backend.model, self.backend.data)
        started = perf_counter()
        try:
            self.segments['retreat'] = prepare_handle_retreat(self.kin, self.checker, self.backend.get_joint_positions(),
                np.asarray(candidate['world_from_control']), np.asarray(destination['control_from_grasp'])[:3, 3],
                self.resources, deadline=self.deadline)
        finally:
            self.timings['retreat'] = self.timings.get('retreat', 0.) + perf_counter() - started
