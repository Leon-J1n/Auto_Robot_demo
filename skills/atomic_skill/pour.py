"""Dry, non-contact pouring orchestration for the demo layer."""
from __future__ import annotations

import numpy as np
from time import perf_counter
from scipy.spatial.transform import Rotation
from kinematics import IKError
from execution.config import ik_joint_step_limit
from copy import deepcopy
from demo.interaction.command_converter import _deep_merge
from demo.interaction.object_library import control_from_grasp_frame


def _transform(record):
    q = np.asarray(record["quaternion_xyzw"], dtype=float)
    t = np.eye(4)
    t[:3, :3] = Rotation.from_quat(q).as_matrix()
    t[:3, 3] = np.asarray(record["position"], dtype=float)
    return t


def _pose_request(transform, *, phase):
    quat = Rotation.from_matrix(transform[:3, :3]).as_quat()
    return {
        "target": {
            "type": "pose", "frame": "world",
            "position": dict(zip("xyz", transform[:3, 3].tolist())),
            "orientation": {"representation": "quaternion", **dict(zip("xyzw", quat.tolist()))},
        },
        "motion": {"path_type": ("joint" if phase == "approach" else "linear"), "phase": phase},
        "planning": {"mode": "auto", "allow_replan": True},
    }


class _UnreachablePourArc(ValueError):
    pass


def pour_configuration_order(parameters):
    if 'gripper_configuration' not in parameters:
        return ('opposed', 'orthogonal')
    config = parameters['gripper_configuration']
    if config == 'opposed':
        return ('opposed',)
    if config == 'orthogonal':
        return ('orthogonal', 'opposed')
    raise ValueError(f'Unknown pour gripper configuration: {config}')


def _outlet_drops(angles, start, end, clearance, stop):
    progress = np.clip((np.minimum(angles, stop) - start) / (end - start), 0., 1.)
    return .5 * clearance * progress**2 * (3. - 2. * progress)


def pour_speed_deg_s(parameters):
    speed = parameters.get('pour_speed_deg_s', 25.)
    if isinstance(speed, bool) or not isinstance(speed, (int, float)) or not np.isfinite(speed) or speed <= 0:
        raise ValueError('pour_speed_deg_s must be a finite positive number in degrees per second')
    return speed


def pour_hold_time_s(parameters):
    duration = parameters.get('pour_hold_time_s', 2.)
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not np.isfinite(duration) or duration < 0:
        raise ValueError('pour_hold_time_s must be a finite nonnegative number in seconds')
    return duration


def _limit_pour_speed(trajectory, kinematics, speed_deg_s, *, minimum_time_scale=1.):
    # A rigidly held container has the same angular speed as the tool.
    # Stretch the whole time law to retain the smooth start and finish.
    stamps = np.asarray(trajectory['timestamps'])
    rotations = Rotation.from_matrix([kinematics.forward(q)['rotation_matrix']
                                      for q in trajectory['time_parameterized_waypoints']])
    turns = (rotations[:-1].inv() * rotations[1:]).magnitude()
    peak = np.max(np.rad2deg(turns) / np.diff(stamps))
    scale = max(minimum_time_scale, peak / speed_deg_s)
    if scale > 1.:
        stamps = stamps * scale
        trajectory.update(timestamps=stamps.tolist(), duration=float(stamps[-1]))


def _staging_offset(tilt_axis, grasp_from_outlet):
    # The opening tilts in the horizontal direction axis × world up.
    direction = np.cross(tilt_axis, [0., 0., 1.])
    direction /= np.linalg.norm(direction)
    # When the pinch center lies exactly on the dividing plane, either
    # side is equivalent. Stage behind the opening in that case.
    return (.06 if direction @ grasp_from_outlet > 1e-9 else -.06) * direction


class DemoPourExecutor:
    """Execute APPROACH, TILT and RETURN around a virtual bottle outlet."""

    def __init__(self, *, resources, backend, kinematics, execute_motion, synchronizer, checker, report, resolver=None):
        self.resources = resources
        self.backend = backend
        self.kinematics = kinematics
        self.execute_motion = execute_motion
        self.sync = synchronizer
        self.checker = checker
        self.report = report
        self.resolver = resolver
        self.motion_overrides = {}

    def _tool_world(self):
        fk = self.kinematics.forward(self.backend.get_joint_positions())
        t = np.eye(4)
        t[:3, :3] = fk["rotation_matrix"]
        t[:3, 3] = fk["position"]
        return t

    def _execute_pose(self, pose, phase, angle, row, *, request_phase=None):
        request = _deep_merge(self.motion_overrides, _pose_request(pose, phase=request_phase or phase))
        result = self.execute_motion(request)
        row["substeps"].append({"phase": phase, "tilt_deg": float(angle), "result": result})
        if not result.get("success"):
            row.update(success=False, status="error", error=result.get("error", {
                "error_code": "POUR_MOTION_FAILED", "failed_stage": phase,
                "error_message": "pour waypoint failed"}))
            return False
        self.sync.sync(self.backend, self.kinematics, self.checker)
        return True

    def _opening_geometry(self, name):
        from demo.interaction.object_library import model_id_for
        from demo.interaction.vlm_grasp import _scaled_model_bounds
        obj = next(o for o in self.resources.scene['objects'] if o['object_name_in_scene'] == name)
        metadata = self.sync.blackboard.model(self.resolver.client, model_id_for(obj))
        lower, upper = _scaled_model_bounds(metadata, obj)
        point = (lower + upper) / 2
        point[2] = upper[2]
        # The opposite bottom corner bounds the entire object's reach about
        # this outlet, including the first few degrees of tilt.
        return point, float(np.linalg.norm(point - lower))

    def _execute_tilt(self, goals, angles, row, recorder):
        """Track all IK knots with one time law and one endpoint settle."""
        from planning.common.errors import PlanningError
        from planning.trajectory.time_parameterization import prepare_continuous_trajectory

        started = perf_counter()
        request = _deep_merge(self.resources.scene['move_defaults'], self.motion_overrides)
        max_step = ik_joint_step_limit(request)
        joints = [self.backend.get_joint_positions()]
        dt = float(self.backend.model.opt.timestep)
        try:
            for angle, goal in zip(angles, goals):
                pose = dict(position=goal[:3, 3], rotation_matrix=goal[:3, :3])
                q = self.kinematics.solve_one(pose, seed=joints[-1], policy='continuous',
                                              max_joint_step=max_step).solution
                joints.append(q)
            trajectory = prepare_continuous_trajectory({'waypoints': joints}, request,
                                                       collision_checker=self.checker, timestep=dt)
            # Leave enough timing margin for a 2x return on the same joint path.
            _limit_pour_speed(trajectory, self.kinematics, row['pour_speed_deg_s'], minimum_time_scale=2.)
        except (IKError, PlanningError):
            if angle > row['descent_start_deg']:
                cutoff = min(angle, row['descent_stop_deg'])
                row['retry_descent_stop_deg'] = next((a for a in reversed(row['waypoint_angles_deg'])
                                                      if row['descent_start_deg'] <= a < cutoff), None)
            raise
        finally:
            row['target_preparation_s'] += perf_counter() - started
        # Time each knot on the final continuous reference for verification
        # and descent recovery, including the instant the outlet reaches the rim.
        references = np.asarray(trajectory['time_parameterized_waypoints'])
        stamps = trajectory['timestamps']
        sample = 0
        knot_times = [0.]
        for knot in joints[1:-1]:
            sample += int(np.argmin(np.linalg.norm(references[sample:] - knot, axis=1)))
            knot_times.append(stamps[sample])
        if recorder is not None:
            for stamp in knot_times:
                recorder.begin_pour_waypoint(round(stamp / dt))
        constraints = request.get('constraints', {})
        orientation = constraints.get('orientation_tolerance')
        trajectory.update(monitor_carry_contact=True, goal_tolerances=dict(
            position_tolerance=constraints.get('position_tolerance'),
            orientation_tolerance=np.deg2rad(orientation) if orientation is not None else None))
        result = self.backend.execute_trajectory(trajectory, timeout=constraints.get('timeout', 30.))
        if not result['motion_completed']:
            raise ValueError((result.get('grasp_error') or {}).get('error_message', '倒水轨迹未完成'))
        self.sync.sync(self.backend, self.kinematics, self.checker)
        row['substeps'].append(dict(phase='tilt', tilt_deg=float(angles[-1]), knot_count=len(joints),
                                    simulation_duration_s=result['simulation_duration']))
        return result['frames'], knot_times, trajectory

    def _return_to_staging(self, trajectory, row):
        path = np.asarray(trajectory['time_parameterized_waypoints'])[::-1]
        stamps = np.asarray(trajectory['timestamps'])
        request = _deep_merge(self.resources.scene['move_defaults'], self.motion_overrides)
        check = self.checker.check_path(np.vstack([self.backend.get_joint_positions(), path]), resolution=.02,
            safety_distance=request['constraints']['safety_distance'])
        if check.in_collision:
            raise ValueError(f'Return pour arc in collision: {check.contacts}')
        result = self.backend.execute_trajectory(dict(time_parameterized_waypoints=path,
            timestamps=(stamps[-1]-stamps[::-1]) / 2., monitor_carry_contact=True,
            goal_tolerances=trajectory['goal_tolerances']),
            timeout=request['constraints'].get('timeout', 30.))
        if not result['motion_completed']:
            raise ValueError('Failed to return pouring container upright')
        self.sync.sync(self.backend, self.kinematics, self.checker)
        row['substeps'].append(dict(phase='return', reference_duration_s=float(stamps[-1] / 2.),
                                    simulation_duration_s=result['simulation_duration']))

    def _reachable_arc(self, pivot, outlet, upright, axis, angles, drops, approach_index,
                       staging_weights, source_from_tool, pinch_in_tool, row, receiving_forward=None):
        """Choose one bottle heading and a continuous IK branch before moving."""
        seed = self.backend.get_joint_positions()
        move_defaults = self.resources.scene.get('move_defaults', {})
        max_step = ik_joint_step_limit(_deep_merge(move_defaults, self.motion_overrides))
        safety = move_defaults.get('constraints', {}).get('safety_distance', .003)
        diagnostics = row['arc_preflight'] = []
        axes = [(az, Rotation.from_euler('z', az, degrees=True).apply(axis)) for az in (0., 30., -30.)]
        yaws = (0., 90., -90., 180., 45., -45., 135., -135.)
        if receiving_forward is not None:
            receiver = np.asarray(receiving_forward, dtype=float)
            horizontal = receiver.copy()
            horizontal[2] = 0.
            length = np.linalg.norm(horizontal)
            if not np.isfinite(length) or length < 1e-6:
                raise ValueError('接水夹爪需要有明确的水平朝向才能规划对向倾倒')
            horizontal /= length
            # Rolling the bottle around the opposing approach direction preserves
            # wrist separation as the opening tips past horizontal.
            axes = [(np.rad2deg(np.arctan2(np.cross(axis, v)[2], np.dot(axis, v))), v)
                    for v in (-horizontal, horizontal)] + axes
            initial = upright @ source_from_tool[:3, 2]
            offset = np.rad2deg(np.arctan2(-receiver[1], -receiver[0]) - np.arctan2(initial[1], initial[0]))
            yaws = [offset + delta for delta in (0., 15., -15., 25., -25.)]
        orthogonal = row.get('gripper_configuration') == 'orthogonal'
        if orthogonal:
            if receiving_forward is None:
                raise ValueError('正交倾倒需要接水臂的实际夹爪朝向')
            tilt_axis = np.cross([0., 0., 1.], -horizontal)
            axes = [(np.rad2deg(np.arctan2(np.cross(axis, tilt_axis)[2], axis @ tilt_axis)), tilt_axis)]
            yaws = [offset + side + delta for delta in (0., 5., -5.) for side in (-90., 90.)]
        for azimuth, tilt_axis in axes:
            for yaw in yaws:
                # Rotation about bottle-local Z changes wrist placement while
                # preserving the outlet position and the opening direction.
                heading = upright @ Rotation.from_euler('z', yaw, degrees=True).as_matrix()
                goals = []
                for angle, drop in zip(angles, drops):
                    rotation = Rotation.from_rotvec(tilt_axis * np.deg2rad(angle)).as_matrix() @ heading
                    bottle = np.eye(4)
                    bottle[:3, :3] = rotation
                    bottle[:3, 3] = pivot - rotation @ outlet
                    bottle[2, 3] -= drop
                    goals.append(bottle @ source_from_tool)
                if receiving_forward is not None:
                    dots = [np.dot(goal[:3, 2], receiver) for goal in goals]
                    if orthogonal and max(abs(dot) for dot in dots) > np.sin(np.deg2rad(10.)):
                        continue
                    if not orthogonal and max(dots) > -np.cos(np.deg2rad(30.)):
                        continue
                approach = goals[approach_index]
                grasp_from_outlet = approach[:3, :3] @ pinch_in_tool + approach[:3, 3] - pivot
                staging_offset = _staging_offset(tilt_axis, grasp_from_outlet)
                for goal, weight in zip(goals, staging_weights):
                    goal[:3, 3] += weight * staging_offset
                poses = [dict(position=g[:3, 3], rotation_matrix=g[:3, :3]) for g in goals]
                attempt = dict(yaw_deg=yaw, tilt_azimuth_deg=azimuth, furthest_waypoint=0)
                diagnostics.append(attempt)
                try:
                    starts = self.kinematics.solve_all(poses[0], seed=seed, max_solutions=8).solutions
                except IKError:
                    continue
                for start_q in starts:
                    if self.checker.check(start_q, safety_distance=safety).in_collision:
                        continue
                    q = start_q
                    for n, pose in enumerate(poses[1:], 1):
                        try:
                            q = self.kinematics.solve_one(pose, seed=q, policy='continuous',
                                                          max_joint_step=max_step).solution
                        except IKError:
                            break
                        if self.checker.check(q, safety_distance=safety).in_collision:
                            break
                        attempt['furthest_waypoint'] = max(attempt['furthest_waypoint'], n)
                    else:
                        row.update(bottle_yaw_adjustment_deg=yaw, tilt_azimuth_adjustment_deg=azimuth)
                        if receiving_forward is not None:
                            row['min_gripper_angle_deg'] = float(np.rad2deg(np.arccos(np.clip(max(dots), -1., 1.))))
                        return goals, staging_offset
        raise _UnreachablePourArc('当前杯位下未找到从起始倾角到终止倾角的连续无碰撞逆解，请调整接水位')

    def _pour_about_outlet(self, parameters, row, source, target, source_pose, target_pose):
        outlet, source_radius = self._opening_geometry(source)
        rim, _ = self._opening_geometry(target)
        bottle = _transform(source_pose)
        cup = _transform(target_pose)
        requested_clearance = float(parameters.get('clearance_m', .10))
        if not np.isfinite(requested_clearance) or requested_clearance <= 0:
            raise ValueError('Invalid pouring clearance')
        safety = self.resources.scene.get('move_defaults', {}).get('constraints', {}).get('safety_distance', .003)
        clearance = max(requested_clearance, source_radius + safety)
        pivot = cup[:3, 3] + cup[:3, :3] @ rim + [0., 0., clearance]
        # Tilt the opening toward the cup, keeping the bottle body on its own arm's side.
        toward = pivot[:3] - bottle[:3, 3]
        toward[2] = 0.
        if np.linalg.norm(toward) < 1e-6:
            raise ValueError('Cannot determine pouring direction with coincident source and target XY')
        up = np.array([0., 0., 1.])
        axis = np.cross(up, toward / np.linalg.norm(toward))
        # Preserve bottle heading but measure the requested angles from world vertical.
        x = bottle[:3, 0].copy()
        x[2] = 0.
        if np.linalg.norm(x) < 1e-6:
            raise ValueError('Expected an upright held pouring container')
        x /= np.linalg.norm(x)
        upright = np.column_stack((x, np.cross(up, x), up))
        start = float(parameters.get('start_tilt_deg', 30.))
        end = float(parameters.get('pour_tilt_deg', 100.))
        step = float(parameters.get('tilt_step_deg', 5.))
        if not (0 <= start < end <= 180 and 0 < step <= 180):
            raise ValueError('Invalid pouring arc')
        source_from_tool = np.linalg.inv(bottle) @ self._tool_world()
        pinch_in_tool = control_from_grasp_frame(self.resources)[:3, 3]
        row.update(mode='dry_pour', fluid_simulated=False, source=source, target=target,
                   pour_speed_deg_s=pour_speed_deg_s(parameters), pour_hold_time_s=pour_hold_time_s(parameters),
                   outlet_local=outlet.tolist(), rim_local=rim.tolist(), clearance_m=clearance,
                   requested_clearance_m=requested_clearance,
                   pivot_world=pivot.tolist(), tilt_angles_deg=[], substeps=[])
        row['gripper_configuration'] = pour_configuration_order(parameters)[0]
        # The horizontal distance remaining is quadratic in tilt progress:
        # translate early and reach zero horizontal slope at the handoff.
        step = min(step, 5.)
        approach_index = max(6, int(np.ceil(start / step)))
        progress = np.linspace(0., 1., approach_index + 1)
        staging_weights = (1. - progress)**2
        angles = [*(progress[:-1] * start), *np.arange(start, end, step), end]
        # A joint-space detour can tip an open container even when both
        # endpoints are upright. Keep every outlet waypoint Cartesian.
        self.motion_overrides = _deep_merge(self.motion_overrides, {'motion': {'path_constraint': 'hard'}})
        # Try the full descent first. Capping it at an earlier waypoint keeps
        # the same prefix, then rotates at constant height through the last angle.
        recorder = getattr(self.backend, 'step_recorder', None)
        max_stop = getattr(recorder, 'descent_stop_deg', None)
        if max_stop is None:
            max_stop = end
        stops = [a for a in angles[approach_index:] if a <= max_stop]
        for i in reversed(range(len(stops))):
            stop = stops[i]
            drops = _outlet_drops(angles, start, end, clearance, stop)
            started = perf_counter()
            try:
                goals, staging_offset = self._reachable_arc(pivot, outlet, upright, axis, angles, drops, approach_index,
                                            staging_weights, source_from_tool, pinch_in_tool, row, target_pose.get('gripper_forward'))
            except _UnreachablePourArc:
                if i == 0:
                    raise
                if recorder is not None and parameters.get('target_pose_from'):
                    row['retry_descent_stop_deg'] = stops[i-1]
                    raise
                continue
            finally:
                row['target_preparation_s'] = row.get('target_preparation_s', 0.) + (perf_counter() - started)
            break
        row.update(descent_start_deg=start, descent_stop_deg=float(stop), target_drop_m=.5 * clearance,
                   planned_drop_m=float(drops[-1]), waypoint_angles_deg=angles, waypoint_drops_m=drops.tolist())
        approach_rotation = goals[approach_index][:3, :3] @ source_from_tool[:3, :3].T
        row.update(staging_offset_world=staging_offset.tolist(), staging_weights=staging_weights.tolist(),
                   upright_rotation_world=(goals[0][:3, :3] @ source_from_tool[:3, :3].T).tolist(),
                   approach_rotation_world=approach_rotation.tolist())
        self.report['active_substep'] = 'pour_stage_upright'
        if not self._execute_pose(goals[0], 'stage_upright', 0., row, request_phase='transit'):
            return row

        def verify_endpoint(goal_angle, expected_outlet):
            measured = _transform(self.sync.blackboard.require_pose(source))
            error = np.linalg.norm(measured[:3, 3] + measured[:3, :3] @ outlet - expected_outlet)
            tilt = float(np.rad2deg(np.arccos(np.clip(measured[2, 2], -1., 1.))))
            row['tilt_angles_deg'].append(tilt)
            row['substeps'][-1].update(outlet_error_m=float(error), measured_tilt_deg=tilt)
            if not self.backend.gripper_controller.get_state().get('holding') or error > .025 or abs(tilt-goal_angle) > 5.:
                raise ValueError(f'Pour verification failed at {goal_angle:g} degrees: outlet error {error:.3f} m, tilt {tilt:.1f}')

        verify_endpoint(0., pivot + staging_offset)
        self.report['active_substep'] = 'pour_tilt'
        if recorder is not None:
            recorder.begin_pour_arc(row, end)
        sim_start = self.backend.data.time
        frames, knot_times, trajectory = self._execute_tilt(goals[1:], angles[1:], row, recorder)
        for frame in frames:
            measured = _transform(frame['objects'][source])
            tilt = np.rad2deg(np.arccos(np.clip(measured[2, 2], -1., 1.)))
            weight = np.interp(frame['simulation_time'] - sim_start, knot_times[:approach_index+1], staging_weights)
            expected = pivot + weight * staging_offset - up * np.interp(tilt, angles, drops)
            error = np.linalg.norm(measured[:3, 3] + measured[:3, :3] @ outlet - expected)
            if error > .025:
                raise ValueError(f'Pour outlet drifted {error * 1000:.2f} mm at {tilt:.1f} degrees')
        verify_endpoint(end, pivot - up * drops[-1])
        self.report['active_substep'] = 'pour_hold'
        if recorder is not None:
            recorder.begin_pour_hold(trajectory['duration'], self.backend.model.opt.timestep)
        hold_start = float(self.backend.data.time)
        self.backend.advance_gripper(row['pour_hold_time_s'])
        self.sync.sync(self.backend, self.kinematics, self.checker)
        row['substeps'].append(dict(phase='hold', simulation_duration_s=float(self.backend.data.time - hold_start)))
        verify_endpoint(end, pivot - up * drops[-1])
        self.report['active_substep'] = 'pour_return'
        if recorder is not None:
            recorder.begin_pour_return()
        self._return_to_staging(trajectory, row)
        verify_endpoint(0., pivot + staging_offset)
        row.update(success=True, status='success', max_tilt_deg=end)
        return row

    def execute(self, parameters, row):
        self.motion_overrides = deepcopy(parameters.get('request', {}))
        source = str(parameters.get("source", ""))
        target = str(parameters.get("target", ""))
        held = getattr(self.backend.gripper_controller, "held_name", None)
        if not source or not target:
            raise ValueError("pour requires source and target")
        if held != source:
            raise ValueError(f"pour requires {source!r} to be held; currently held={held!r}")
        self.sync.sync(self.backend, self.kinematics, self.checker)
        board = self.sync.blackboard
        source_pose = board.require_pose(source)
        target_pose = board.require_pose(target)

        if parameters.get('opening_geometry') == 'aabb_top':
            if parameters.get('target_pose_from'):
                recorder = getattr(self.backend, 'step_recorder', None)
                if recorder is None:
                    raise ValueError('A receiving-arm pose requires dual-arm execution')
                target_pose = recorder.receiving_pose(parameters['target_pose_from'], target)
            return self._pour_about_outlet(parameters, row, source, target, source_pose, target_pose)

        outlet = np.asarray(parameters.get("outlet_offset_object", [0.0, 0.0, 0.15]), dtype=float)
        opening_axis = np.asarray(parameters.get("opening_axis_object", [0.0, 0.0, 1.0]), dtype=float)
        tilt_axis = np.asarray(parameters.get("tilt_axis_object", [1.0, 0.0, 0.0]), dtype=float)
        for value, name in ((outlet, "outlet_offset_object"), (opening_axis, "opening_axis_object"), (tilt_axis, "tilt_axis_object")):
            if value.shape != (3,) or not np.all(np.isfinite(value)):
                raise ValueError(f"{name} must contain three finite values")
        if np.linalg.norm(opening_axis) < 1e-9 or np.linalg.norm(tilt_axis) < 1e-9:
            raise ValueError("opening_axis_object and tilt_axis_object must be non-zero")
        opening_axis /= np.linalg.norm(opening_axis)
        tilt_axis /= np.linalg.norm(tilt_axis)

        target_offset = np.asarray(parameters.get("target_offset_object", [0.0, 0.0, 0.08]), dtype=float)
        target_world = _transform(target_pose)
        target_point = target_world @ np.r_[target_offset, 1.0]
        target_point[2] += float(parameters.get("clearance_m", 0.08))
        xy_tolerance = float(parameters.get("outlet_xy_tolerance_m", 0.025))
        opening_down_threshold = float(parameters.get("opening_down_threshold", 0.5))
        start_deg = float(parameters.get("start_tilt_deg", 0.0))
        end_deg = float(parameters.get("pour_tilt_deg", 140.0))
        step_deg = float(parameters.get("tilt_step_deg", 10.0))
        if not (0.0 <= start_deg < end_deg <= 180.0 and step_deg > 0.0):
            raise ValueError("invalid pour tilt parameters")

        source_world = _transform(source_pose)
        tool_world = self._tool_world()
        tool_from_source = np.linalg.inv(tool_world) @ source_world
        base_rotation = source_world[:3, :3]
        down = np.array([0.0, 0.0, -1.0])
        row.update(mode="dry_pour", fluid_simulated=False, source=source, target=target,
                   substeps=[], phases=["APPROACH", "TILT", "RETURN"])

        # APPROACH: keep the bottle upright and place its outlet above the target.
        approach = np.eye(4)
        approach[:3, :3] = base_rotation
        approach[:3, 3] = target_point[:3] - base_rotation @ outlet
        approach_outlet = approach[:3, 3] + approach[:3, :3] @ outlet
        approach_xy_error = float(np.linalg.norm(approach_outlet[:2] - target_point[:2]))
        row["approach_outlet_xy_error_m"] = approach_xy_error
        if approach_xy_error > xy_tolerance:
            raise ValueError("APPROACH cannot place the outlet over the target region")
        self.report["active_substep"] = "pour_approach"
        # Lift vertically first so the horizontal approach does not sweep the table.
        lift = approach.copy()
        lift[:3, 3] = source_world[:3, 3]
        lift[:3, 3][2] = max(float(source_world[2, 3] + 0.22), float(approach[2, 3]))
        if not self._execute_pose(lift @ np.linalg.inv(tool_from_source), "approach_lift", start_deg, row, request_phase="approach"):
            return row
        if not self._execute_pose(approach @ np.linalg.inv(tool_from_source), "approach", start_deg, row):
            return row

        # Re-measure the fixed grasp transform after approach.
        self.sync.sync(self.backend, self.kinematics, self.checker)
        source_world = _transform(board.require_pose(source))
        tool_from_source = np.linalg.inv(self._tool_world()) @ source_world
        row["tilt_angles_deg"] = []

        def run_angle(angle, phase):
            relative = Rotation.from_rotvec(tilt_axis * np.deg2rad(angle)).as_matrix()
            source_rotation = base_rotation @ relative
            source_pose = np.eye(4)
            source_pose[:3, :3] = source_rotation
            source_pose[:3, 3] = target_point[:3] - source_rotation @ outlet
            outlet_world = source_pose[:3, 3] + source_rotation @ outlet
            opening_world = source_rotation @ opening_axis
            xy_error = float(np.linalg.norm(outlet_world[:2] - target_point[:2]))
            down_component = float(np.dot(opening_world, down))
            row["tilt_angles_deg"].append(float(angle))
            if xy_error > xy_tolerance:
                row.update(success=False, status="error", error={
                    "error_code": "POUR_OUTLET_DRIFT", "failed_stage": phase,
                    "error_message": f"outlet XY error {xy_error:.4f} m exceeds tolerance"})
                return False
            if phase == "tilt" and angle >= end_deg and down_component < opening_down_threshold:
                row.update(success=False, status="error", error={
                    "error_code": "POUR_OPENING_NOT_DOWN", "failed_stage": phase,
                    "error_message": f"opening down component {down_component:.3f} is below threshold"})
                return False
            self.report["active_substep"] = f"pour_{phase}"
            return self._execute_pose(source_pose @ np.linalg.inv(tool_from_source), phase, angle, row)

        for angle in list(np.arange(start_deg + step_deg, end_deg, step_deg)) + [end_deg]:
            if not run_angle(float(angle), "tilt"):
                return row
        for angle in list(np.arange(end_deg - step_deg, start_deg, -step_deg)) + [start_deg]:
            if not run_angle(float(angle), "return"):
                return row

        row.update(success=True, status="success", max_tilt_deg=end_deg,
                   outlet_xy_tolerance_m=xy_tolerance, opening_down_threshold=opening_down_threshold,
                   waypoint_count=len(row["substeps"]))
        return row


