"""Plan per-arm candidates and validate their controls on one MuJoCo clock."""
from copy import copy
import json
import time
from bisect import bisect_right
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import mujoco
import numpy as np
from scipy.spatial.transform import Rotation

from demo.dual_workers import CandidateFailure, CandidateWorkers
from execution.resources import component
from execution.resources.joints import joint_names
from skills.atomic_skill.pour import pour_configuration_order


# The bridge can install per-process file isolation before native libraries load.
candidate_initializer = None


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def _arm_view(scene, binding, other_id):
    excluded = {other_id}
    for _ in scene['objects']:
        for obj in scene['objects']:
            if component(obj, 'Transform').get('parent') in excluded:
                excluded.add(obj['object_id_in_scene'])
    peer = next(o for o in scene['objects'] if o['object_id_in_scene'] == other_id)
    return {**scene, 'scene_config': {'arm_count': 1, 'arms': [{**binding, 'arm_name': 'arm1'}],
                                      'peer_base_position': component(peer, 'Transform')['position']},
            'objects': [obj for obj in scene['objects'] if obj['object_id_in_scene'] not in excluded]}


class ControlTrace:
    def __init__(self, channel, pose_exports):
        self.channel = channel
        self.pose_exports = pose_exports
        self.arc = None
        self.command = None
        self.samples = []
        self.actions = []
        self.receiving = None
        self.descent_stop_deg = None

    def _submit(self, *, pose=None, error=None):
        self.channel.send(dict(command=self.command, samples=np.asarray(self.samples), actions=self.actions,
                               arc=self.arc, pose=pose, error=error))
        reply = self.channel.recv()
        if reply != 'accepted' and not isinstance(reply, dict):
            raise RuntimeError('Dual-arm candidate cancelled')
        self.samples.clear()
        self.actions.clear()
        self.arc = None
        return reply

    def start(self, command_id, command, *, placement_backend=None):
        if self.command is None:
            self._submit()  # setup controls
        self.command = command_id
        if placement_backend is not None:
            packet = self.channel.recv()
            if not packet or packet[:2] != ('start_place', command_id):
                raise RuntimeError('Placement cancelled before the shared pour completed')
            data = placement_backend.data
            for name, qpos, qvel in packet[2]:
                joint = data.joint(name)
                joint.qpos[:], joint.qvel[:] = qpos, qvel
            mujoco.mj_forward(placement_backend.model, data)
        if command['skill_name'] == 'pour' and command['parameters'].get('target_pose_from') and self.receiving is None:
            self.receiving = self.channel.recv()
            if self.receiving is None:
                raise RuntimeError('Dual-arm pour cancelled')

    def pour_checkpoint(self, backend):
        # The worker is speculative. Keep the same MjData object so that the
        # controller and collision checker still reference it after rollback.
        state = copy(backend.data)
        limits = backend.model.actuator_forcerange.copy()
        steps = backend.physics_steps
        gripper = backend.gripper_controller
        hold = gripper.filtered_hold_force, gripper._holding

        def restore():
            mujoco.mj_copyData(backend.data, backend.model, state)
            backend.model.actuator_forcerange[:] = limits
            backend.physics_steps = steps
            gripper.filtered_hold_force, gripper._holding = hold

        return restore

    def completed(self, backend, row):
        pose = None
        if self.command in self.pose_exports and row.get('success'):
            name = self.pose_exports[self.command]
            if backend.gripper_controller.held_name != name or not backend.gripper_controller.get_state()['holding']:
                raise ValueError(f'{self.command}: receiving arm is not holding {name}')
            pose = dict(backend.get_state()['objects'][name])
            pose['gripper_forward'] = backend.data.site('grasp_center').xmat.reshape(3, 3)[:, 2].tolist()
            pose = (self.command, name, pose)
        error = None if row.get('success') else row.get('error') or {'message': 'Planning failed'}
        if error and 'retry_descent_stop_deg' in row:
            error = dict(error, retry_descent_stop_deg=row['retry_descent_stop_deg'])
        reply = self._submit(pose=pose, error=error)
        if reply == 'accepted':
            self.receiving = None
            self.descent_stop_deg = None
        else:
            self.descent_stop_deg = reply.get('descent_stop_deg')
        return reply

    def receiving_pose(self, command_id, name):
        message = self.receiving
        if not message or message[:2] != (command_id, name):
            raise ValueError(f'Missing receiving pose of {name} from command {command_id}')
        return message[2]

    def begin_pour_arc(self, row, end_angle):
        self.arc = dict(
            start=len(self.samples), source=row['source'], target=row['target'],
            outlet=row['outlet_local'], rim=row['rim_local'], clearance=row['clearance_m'], end=end_angle,
            angles=row['waypoint_angles_deg'], drops=row['waypoint_drops_m'], stop=row['descent_stop_deg'],
            descent_start=row['descent_start_deg'], waypoint_starts=[],
            staging_offset=np.asarray(row['staging_offset_world']),
            staging_weights=row['staging_weights'], upright_rotation=np.asarray(row['upright_rotation_world']),
            approach_progress=np.linspace(0., 1., len(row['staging_weights'])),
            approach_rotvec=Rotation.from_matrix(np.asarray(row['approach_rotation_world'])
                @ np.asarray(row['upright_rotation_world']).T).as_rotvec(),
            configuration=row['gripper_configuration'] if 'min_gripper_angle_deg' in row else None)

    def begin_pour_waypoint(self, step_offset=0):
        step = len(self.samples) + step_offset
        self.arc['waypoint_starts'].append(step)
        if len(self.arc['waypoint_starts']) == len(self.arc['staging_weights']):
            self.arc['full_tilt_start'] = step

    def begin_pour_hold(self, forward_duration, timestep):
        self.arc.update(hold_start=len(self.samples), forward_steps=forward_duration / timestep)

    def begin_pour_return(self):
        self.arc['return_start'] = len(self.samples)

    def pour_completed(self):
        self.channel.send(('pour_completed', self.command))

    def initialized(self, backend, needs_perception):
        self.channel.send((backend.data.qpos.copy(), backend.data.ctrl.copy(), needs_perception))
        if self.channel.recv() != 'ready':
            raise RuntimeError('Dual-arm initialization cancelled')

    def observe(self, resolver, commands):
        backend = resolver.backend
        self.channel.send((backend.data.qpos.copy(), backend.data.time, resolver.client.base_url,
                           backend.object_ids, commands))
        payload = self.channel.recv()
        if payload is None:
            raise RuntimeError('Shared global observation cancelled')
        observation, candidates, objects = payload
        for key, entry in candidates.items():
            support = backend._id(mujoco.mjtObj.mjOBJ_BODY, entry.pop('support_body_name'))
            resolver.blackboard.operation_candidates[key] = dict(entry, support_body_id=support)
        resolver.observed_objects = {name: pose for name, pose in objects.items() if name in backend.object_ids}
        return observation

    def __call__(self, backend):
        model, data = backend.model, backend.data
        self.samples.append(np.r_[data.ctrl, data.qfrc_applied[backend.dof_indices],
                                  model.actuator_forcerange[:, 1]].copy())


class PourConfigurationFailure(ValueError):
    def __init__(self, command_id, reason, retry_stop=None):
        self.command_id = command_id
        self.reason = reason
        self.retry_stop = retry_stop
        super().__init__(command_id, reason)

    def __str__(self):
        return self.reason


def _forward_arc_step(arc, step):
    if 'return_start' in arc and step >= arc['return_start']:
        # Return follows the time-reversed reference, without forward endpoint settling.
        return arc['start'] + max(0., arc['forward_steps'] - 2. * (step - arc['return_start']))
    return step


def _earlier_descent_stop(arc, step):
    if not arc:
        return None
    index = bisect_right(arc['waypoint_starts'], _forward_arc_step(arc, step))
    cutoff = min(arc['stop'], arc['angles'][index])
    return next((angle for angle in reversed(arc['angles'])
                 if arc['descent_start'] <= angle < cutoff), None)


def _candidate(path, task, scene, options, pose_exports, *, channel):
    from demo.run_demo import _run, _scene_coordinator
    path.mkdir(parents=True)
    _write(path / 'scene.json', scene)
    _write(path / 'task.json', task)
    if not task['commands']:
        # The stationary peer needs a model and initial state, but no planner.
        from execution.backends.mujoco.backend import MuJoCoExecutionBackend
        coordinator = _scene_coordinator(path / 'scene.json', options.get('catalog'))
        resources = coordinator.resolve(task)
        backend = MuJoCoExecutionBackend()
        try:
            backend.load(resources, path / 'output/runtime/mujoco')
            channel.send((backend.data.qpos.copy(), backend.data.ctrl.copy(), False))
        finally:
            backend.close()
        return
    trace = ControlTrace(channel, pose_exports)
    result = _run(path / 'task.json', output_dir=path / 'output', step_recorder=trace, **options)
    if not result['success']:
        error = result.get('error') or {}
        failed = next((row for row in reversed(result.get('steps', [])) if not row.get('success')), {})
        if failed.get('gripper_configuration') in ('opposed', 'orthogonal'):
            error = dict(error, failed_pour_command=failed['command_id'])
        raise CandidateFailure(path.name, dict(error or {'error_message': result.get('status')},
                                               command_id=failed.get('command_id')))


def _combined_xml(paths, robot_names, output):
    # Keep the shared environment once. Import only the second robot and the
    # assets, actuators and constraint references needed by its subtree.
    left, right = [ET.parse(path).getroot() for path in paths]
    body = right.find(f"./worldbody/body[@name='{robot_names[1]}']")
    assets = list(right.find('asset'))
    names = {node.get('name') for node in body.iter() if node.get('name')}
    needed = {value for node in body.iter() for key, value in node.attrib.items()
              if key in ('mesh', 'material', 'texture')}
    needed.update(node.get('texture') for node in assets if node.get('name') in needed)
    nodes = [node for node in assets if node.get('name') in needed]
    names.update(node.get('name') for node in nodes)
    sections = [('asset', nodes), ('worldbody', [body])]
    for section in ('actuator', 'contact', 'equality'):
        children = right.findall(f'{section}/*')
        sections.append((section, children))
        names.update(node.get('name') for node in children if node.get('name'))
    for section, children in sections:
        dest = left.find(section)
        if dest is None:
            dest = ET.SubElement(left, section)
        for child in children:
            for node in child.iter():
                for key in ('name', 'mesh', 'material', 'texture', 'joint', 'joint1', 'joint2', 'body1', 'body2'):
                    if node.get(key) in names:
                        node.set(key, 'arm2__' + node.get(key))
            dest.append(child)
    ET.ElementTree(left).write(output, encoding='utf-8')



def _copy_joints(source, target, qpos, dest, arm, *, copy_environment=False):
    prefix = 'arm2__' if arm else ''
    for joint in range(source.njnt):
        name = prefix + source.joint(joint).name
        target_joint = mujoco.mj_name2id(target, mujoco.mjtObj.mjOBJ_JOINT, name)
        if target_joint < 0 and arm:
            if not copy_environment:
                continue
            target_joint = mujoco.mj_name2id(target, mujoco.mjtObj.mjOBJ_JOINT, source.joint(joint).name)
        if target_joint < 0:
            raise ValueError(f'Missing joint in shared scene: {name}')
        count = 7 if source.jnt_type[joint] == mujoco.mjtJoint.mjJNT_FREE else 1
        start, end = source.jnt_qposadr[joint], target.jnt_qposadr[target_joint]
        dest[end:end+count] = qpos[start:start+count]


def _global_observation(model, data, resolutions, scene, packets, sources):
    from execution.backends.mujoco.backend import MuJoCoExecutionBackend
    from execution.runtime.state import TargetBlackboard
    from demo.interaction import visual_targets
    from demo.interaction.vlm_grasp import VLMGraspResolver
    from demo.run_demo import _run_global_perception
    from services.object_library import ObjectLibraryClient

    class ObservationBackend(MuJoCoExecutionBackend):
        def get_state(self):
            return dict(simulation_time=float(self.data.time), objects={
                name: dict(position=self.data.xpos[b].tolist(),
                           quaternion_xyzw=self.data.xquat[b][[1, 2, 3, 0]].tolist())
                for name, b in self.object_ids.items()})

    backend = ObservationBackend()
    backend.model, backend.data = model, copy(data)
    backend._cameras, backend._camera_renderers = None, {}
    backend._camera_resolutions = resolutions
    backend.object_ids = {}
    commands = []
    for arm, (positions, timestamp, url, ids, steps) in packets.items():
        _copy_joints(sources[arm], model, positions, backend.data.qpos, arm, copy_environment=arm == min(packets))
        backend.data.time = timestamp
        for name in ids:
            body = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, name)
            if body >= 0:
                backend.object_ids[name] = body
        commands.extend(dict(step, arm=f'arm{arm+1}') for step in steps)
    mujoco.mj_forward(model, backend.data)
    board = TargetBlackboard()
    board.register_scene(scene)
    resolver = VLMGraspResolver(ObjectLibraryClient(url), board, backend,
        visual_targets=visual_targets.infer_visual_targets(commands),
        command_point_types=visual_targets.infer_command_point_types(commands),
        command_place_cycles=visual_targets.infer_command_place_cycles(commands),
        command_place_parameters=visual_targets.infer_command_place_parameters(commands))
    resolver.closing_grasps = visual_targets.picks_for_push(commands)
    resolver.handle_links = {str(step['command_id']): step['parameters']['link'] for step in commands
                             if step['parameters'].get('link')}
    try:
        report = _run_global_perception(resolver, commands, SimpleNamespace(scene=scene))
        if report['status'] == 'failed':
            raise ValueError(f"Shared global observation failed: {report.get('reason') or report['missing']}")
        candidates = {}
        for key, entry in board.operation_candidates.items():
            candidate = entry.copy()
            candidate['support_body_name'] = model.body(candidate.pop('support_body_id')).name
            candidates[key] = candidate
        return report, candidates, resolver.observed_objects
    finally:
        backend.close()


class Interference(Exception):
    pass


def _validated_groups(batch, preview):
    """Recheck the right path after the caller executes the left path."""
    try:
        preview(batch)
    except Interference:
        if len(batch) != 2 or any(cid is None for _, cid in batch):
            raise
        for item in sorted(batch):
            preview([item])
            yield [item]
    else:
        yield batch


def _pour_preparation_batches(batches, deliveries):
    """Pair a receiving move with its consumer without relaxing the tilt dependency."""
    index = 0
    while index < len(batches):
        batch = batches[index]
        index += 1
        if len(batch) == 1 and index < len(batches) and len(batches[index]) == 1:
            other = batches[index][0]
            if other[1] in deliveries and deliveries[other[1]] == batch[0][1]:
                yield [*batch, other], True
                index += 1
                continue
        yield batch, False


def _validated_pour_sections(batch, check_pair, preview_single, fallbacks):
    """Try the entire overlapping plan on a copy before committing either arm."""
    receiver, pour = batch
    try:
        check_pair(batch, paired=True)
    except (Interference, ValueError) as exc:
        fallbacks.append(dict(commands=[receiver[1], pour[1]], reason=str(exc)))
        for item in (receiver, pour):
            preview_single([item])
            yield [item], None
    else:
        yield batch, 'stage'
        yield [pour], 'after_stage'


def _preview_pour_candidates(batch, check, configurations, retry, attempts, start_s, orders):
    # Prefer the requested descent in both configurations before decreasing
    # the drop. Keep the configured preference when descent lengths tie.
    pending = {cid: [(other, None) for other in order[order.index(configurations[cid]) + 1:]]
               for cid, order in orders.items()}
    while True:
        try:
            check(batch)
            return
        except PourConfigurationFailure as exc:
            cid = exc.command_id
            if cid not in configurations:
                raise
            config = configurations[cid]
            attempts.append(dict(configurations={cid: config}, start_s=start_s, success=False,
                                 error=dict(message=str(exc), type=type(exc).__name__)))
            choices = pending[cid]
            if exc.retry_stop is not None:
                choices.append((config, exc.retry_stop))
            if not choices:
                raise
            selected = max(choices, key=lambda choice: (
                float('inf') if choice[1] is None else choice[1], choice[0] == orders[cid][0]))
            choices.remove(selected)
            next_config, stop = selected
            configurations[cid] = next_config
            if stop is None:
                print(f'pour_fallback|command={cid}|{config} -> {next_config}|{exc}', flush=True)
                retry(cid)
            else:
                attempts[-1]['retry_descent_stop_deg'] = stop
                print(f'pour_descent_retry|command={cid}|{next_config}|hold_height_from_deg={stop:g}|{exc}', flush=True)
                retry(cid, stop)


def _timeline(commands):
    ids = {c['command_id'] for c in commands}
    if len(ids) != len(commands):
        raise ValueError('Duplicate command ID')
    deps = {}
    previous = {}
    for cmd in commands:
        cid, arm = cmd['command_id'], cmd['arm']
        deps[cid] = set(cmd.get('depends_on', []))
        if arm in previous:
            deps[cid].add(previous[arm])
        previous[arm] = cid
    pending = dict(deps)
    done = set()
    waves = []
    while pending:
        ready = sorted((cid for cid, requires in pending.items() if requires <= done),
                       key=lambda cid: next(c['arm'] for c in commands if c['command_id'] == cid))
        if not ready:
            raise ValueError('Unknown or cyclic command dependencies')
        waves.append(ready)
        done.update(ready)
        for cid in ready:
            del pending[cid]
    return waves


def run_dual(task, scene, output, *, viewer, **options):
    runtime = output / 'runtime'
    workers = CandidateWorkers()
    report = dict(request_id=task['request_id'], success=False, execution_started=False, steps=[])
    if options.get('pts_estimate'):
        report['pose_estimator'] = 'pts_estimate'
    view = None
    try:
        bindings = sorted(scene['scene_config']['arms'], key=lambda b: b['arm_name'])
        if ([b['arm_name'] for b in bindings] != ['arm1', 'arm2']
                or len({b['object_id_in_scene'] for b in bindings}) != 2
                or any(b['arm_in_robot'] != 'arm1' for b in bindings)):
            raise ValueError('Dual-arm execution requires two distinct single-arm robot instances')
        objects = {o['object_id_in_scene']: o for o in scene['objects']}
        from skills.task_skill import expand_dual_tasks
        commands = expand_dual_tasks(task['commands'], scene)
        if not commands:
            raise ValueError('commands must be a non-empty array')
        if any(c.get('arm') not in ('arm1', 'arm2') for c in commands):
            raise ValueError('Each command must name a configured scene arm')
        waves = _timeline(commands)
        # A staging move and the following arc require the same IK branch.
        # Plan their candidate together, then execute the two trace sections
        # under their own command IDs at the shared rendezvous.
        staging_moves = {cmd['command_id']: cmd['parameters']['staging_pose_from']
                         for cmd in commands if cmd['skill_name'] == 'pour'
                         and 'staging_pose_from' in cmd['parameters']}
        by_id = {cmd['command_id']: cmd for cmd in commands}
        for tilt, stage in staging_moves.items():
            move = by_id.get(stage, {})
            if (move.get('skill_name') != 'move_to' or move['parameters'].get('target') != 'pour_staging'
                    or move['arm'] != by_id[tilt]['arm'] or stage not in by_id[tilt]['depends_on']):
                raise ValueError('staging_pose_from must identify a dependent pouring-arm staging move')
        stage_ids = set(staging_moves.values())
        commands = [cmd for cmd in commands if cmd['command_id'] not in stage_ids]
        waves = [[cid for cid in wave if cid not in stage_ids] for wave in waves]
        paths = [runtime / b['arm_name'] for b in bindings]
        names = [objects[b['object_id_in_scene']]['object_name_in_scene'] for b in bindings]
        grouped = [[c for c in commands if c['arm'] == b['arm_name']] for b in bindings]
        pose_exports = [{}, {}]
        peer_facing_grasps = [set(), set()]
        deliveries = {}
        for cmd in commands:
            params = cmd['parameters']
            origin = params.get('target_pose_from')
            if cmd['skill_name'] != 'pour' or not origin:
                continue
            producer = by_id.get(origin, {})
            if (origin not in cmd.get('depends_on', []) or producer.get('arm') == cmd['arm']
                    or producer.get('skill_name') != 'move_to' or params.get('opening_geometry') != 'aabb_top'):
                raise ValueError('target_pose_from must identify a dependent receiving-arm move_to')
            src = int(producer['arm'] == 'arm2')
            pose_exports[src][origin] = params['target']
            deliveries[cmd['command_id']] = origin
            if producer['parameters'].get('face_peer_arm'):
                # Both arms approach from their own side. Otherwise the
                # waiting pouring wrist can occupy the receiving cup's path.
                peer_facing_grasps[src].add(params['target'])
                peer_facing_grasps[1-src].add(params['source'])
        workers.retryable.update(deliveries)
        xmls = [p / 'output/runtime/mujoco/scene.mjcf.xml' for p in paths]
        for i, binding in enumerate(bindings):
            arm_task = {**task, 'scene_file': 'scene.json',
                        'commands': [{**c, 'arm': 'arm1', 'depends_on': []} for c in grouped[i]]}
            arm_scene = _arm_view(scene, binding, bindings[1-i]['object_id_in_scene'])
            arm_scene['scene_config']['face_peer_on_pick'] = sorted(peer_facing_grasps[i])
            worker_options = dict(options, scene_arm=binding['arm_name']) if options.get('pts_estimate') else options
            workers.start(_candidate, (paths[i], arm_task, arm_scene, worker_options, pose_exports[i]), candidate_initializer)
        channels = workers.channels
        initial = [workers.receive(i) for i in range(len(bindings))]
        shared_xml = output / 'runtime/dual.mjcf.xml'
        _combined_xml(xmls, names, shared_xml)
        from sensors.camera_mujoco.scene import load_scene_with_cameras
        model, resolutions = load_scene_with_cameras(shared_xml, paths[0] / 'scene.json')
        data = mujoco.MjData(model)
        sources = [mujoco.MjModel.from_xml_path(str(xml)) for xml in xmls]
        for i, (q0, ctrl0, _) in enumerate(initial):
            _copy_joints(sources[i], model, q0, data.qpos, i)
            prefix = 'arm2__' if i else ''
            for actuator, value in enumerate(ctrl0):
                data.ctrl[model.actuator(prefix + sources[i].actuator(actuator).name).id] = value
        mujoco.mj_forward(model, data)
        if viewer:
            from mujoco import viewer as mjviewer
            view = mjviewer.launch_passive(model, data, show_left_ui=False, show_right_ui=False)
            view.sync()
        active = [i for i, group in enumerate(grouped) if group]
        for i in active:
            channels[i].send('ready')
        packets = {i: workers.receive(i) for i, (_, _, needs) in enumerate(initial) if needs}
        if packets:
            observation, entries, poses = _global_observation(model, data, resolutions, scene, packets, sources)
            report['global_perception'] = observation
            for i, packet in packets.items():
                keys = {str(c['command_id']) for c in packet[-1]}
                channels[i].send((observation, {k: v for k, v in entries.items() if k in keys}, poses))
        arm_ctrl, arm_dof, traces = [], [], []
        body_owner = np.full(model.nbody, -1)
        pickups = {}
        placements = {}
        pour_arcs = {}
        for i in range(len(bindings)):
            source = sources[i]
            prefix = 'arm2__' if i else ''
            root = model.body(prefix + names[i]).id
            for body in range(root, model.nbody):
                if body == root or body_owner[model.body_parentid[body]] == i:
                    body_owner[body] = i
            act = [model.actuator(prefix + source.actuator(a).name).id for a in range(source.nu)]
            driver = component(objects[bindings[i]['object_id_in_scene']], 'RobotDriver')
            dof = [model.jnt_dofadr[model.joint(prefix + n).id] for n in joint_names(driver)]
            arm_ctrl.append(act)
            arm_dof.append(dof)
            traces.append({})
            for cmd in grouped[i]:
                if cmd['skill_name'] == 'PlaceOn' and cmd['parameters'].get('return_to_pickup'):
                    pickup = cmd['parameters']['return_to_pickup']
                    placements[cmd['command_id']] = pickups[pickup][1]
                if cmd['skill_name'] == 'PickUp':
                    obj = objects[cmd['parameters']['target']]
                    bid = model.body(obj['object_name_in_scene']).id
                    pickups[cmd['command_id']] = (i, bid, float(cmd['parameters']['distance']))
        mujoco.mj_forward(model, data)
        # Hold all idle joints, including the gripper, in preview and execution.
        if len(active) == 1:
            idle = 1 - active[0]
            idle_dofs = np.flatnonzero(body_owner[model.dof_bodyid] == idle)
            widths = np.diff(np.append(model.jnt_qposadr, model.nq))
            idle_qpos = np.flatnonzero(np.repeat(body_owner[model.jnt_bodyid] == idle, widths))
            idle_pose = data.qpos[idle_qpos].copy()
        initial_heights = {cid: data.xpos[bid, 2] for cid, (_, bid, _) in pickups.items()}
        original_poses = {}
        report['schedule'] = []
        cmd_arm = {c['command_id']: int(c['arm'] == 'arm2') for c in commands}
        from demo.codegen.trace import PhysicsTrace
        recorded = PhysicsTrace(model)
        action_batches = {}
        if len(active) == 1:
            recorded.idle_qpos, recorded.idle_dofs = idle_qpos, idle_dofs
        # Setup is part of each candidate and runs once, before the first command.
        batches = [[(i, None) for i in active]] + [
            [(cmd_arm[cid], cid) for cid in wave] for wave in waves if wave]
        held = {}
        from execution.config import trajectory_settings
        from execution.output.trajectory_export import write_traj
        fps = trajectory_settings(scene)['fps']
        frames = []
        joint_tracks = {}
        body_tracks = {}
        robot_ids = [b['object_id_in_scene'] for b in bindings]
        for obj in objects.values():
            oid, name = obj['object_id_in_scene'], obj['object_name_in_scene']
            parent_id = component(obj, 'RobotAttachment').get('parent_object_id', oid)
            prefix = 'arm2__' if parent_id == robot_ids[1] else ''
            joints = joint_names(component(obj, 'RobotDriver'))
            if joints:
                joint_prefix = prefix if parent_id in robot_ids else name + '__'
                joint_tracks[oid] = {n: model.jnt_qposadr[model.joint(joint_prefix + n).id] for n in joints}
            bid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, prefix + name)
            if bid >= 0:
                body_tracks[name] = bid

        def snapshot(state, label):
            return dict(command_id=label, frame_index=len(frames), simulation_time=float(state.time),
                        scene_driver_joints={str(oid): {n: float(state.qpos[j]) for n, j in track.items()}
                                             for oid, track in joint_tracks.items()},
                        objects={name: dict(position=state.xpos[b].tolist(),
                                            quaternion_xyzw=state.xquat[b][[1, 2, 3, 0]].tolist())
                                 for name, b in body_tracks.items()})
        frames.append(snapshot(data, 'setup'))
        pads = [[{model.body(('arm2__' if i else '') + f'robotiq_2f85_{side}_{part}').id
                  for part in ('pad', 'silicone_pad')} for side in ('left', 'right')]
                if any(owner == i for owner, _, _ in pickups.values()) else [] for i in range(2)]

        def verify_grip(state, cid):
            i, bid, height = pickups[cid]
            contacts = state.contact
            a, b = model.geom_bodyid[contacts.geom1], model.geom_bodyid[contacts.geom2]
            touching = set(a[model.body_weldid[b] == bid]) | set(b[model.body_weldid[a] == bid])
            if not all(touching & side for side in pads[i]):
                raise ValueError(f'{cid}: target lacks bilateral gripper contact in shared scene')
            if state.xpos[bid, 2] < initial_heights[cid] + height * .75:
                raise ValueError(f'{cid}: shared simulation did not lift target')

        def verify_pour(state, cid, arc, step, final, record):
            source, target = (model.body(arc[key]).id for key in ('source', 'target'))
            rotation = state.xmat[source].reshape(3, 3)
            outlet = state.xpos[source] + rotation @ arc['outlet']
            rim = state.xpos[target] + state.xmat[target].reshape(3, 3) @ arc['rim']
            tilt = np.rad2deg(np.arccos(np.clip(rotation[2, 2], -1., 1.)))
            expected_gap = arc['clearance'] - np.interp(tilt, arc['angles'], arc['drops'])
            offset = outlet - rim - [0., 0., expected_gap]
            staging = arc['staging_offset']
            path_step = _forward_arc_step(arc, step)
            if path_step <= arc['full_tilt_start']:
                weights = arc['staging_weights']
                starts = arc['waypoint_starts'][:len(weights)]
                weight = np.interp(path_step, starts, weights)
                progress = np.interp(path_step, starts, arc['approach_progress'])
                desired = Rotation.from_rotvec(progress * arc['approach_rotvec']).as_matrix() @ arc['upright_rotation']
                cosine = (np.sum(desired * rotation) - 1.) / 2.
                attitude_error = float(np.rad2deg(np.arccos(np.clip(cosine, -1., 1.))))
                if attitude_error > 5.:
                    raise ValueError(f'Shared approaching pour missed attitude by {attitude_error:.1f} degrees')
                offset -= weight * staging
                if record and step < arc['hold_start']:
                    approach = report.setdefault('pour_approach', {}).setdefault(cid, {})
                    approach['max_attitude_error_deg'] = max(approach.get('max_attitude_error_deg', 0.), attitude_error)
                    ray = staging[:2] / np.linalg.norm(staging[:2])
                    if step == arc['start']:
                        delta = outlet[:2] - rim[:2]
                        approach.update(staging_projection_m=float(delta @ ray),
                                        staging_lateral_error_m=float(abs(delta[0]*ray[1] - delta[1]*ray[0])))
                    if step == arc['full_tilt_start']:
                        pinch = state.site(('arm2__' if held[source] else '') + 'grasp_center').xpos
                        approach.update(arrival_tilt_deg=float(tilt), outlet_position_error_m=float(np.linalg.norm(offset)),
                                        pinch_projection_m=float((pinch - outlet)[:2] @ ray))
            error = np.linalg.norm(offset)
            if error > .025:
                raise ValueError(f'Shared pour outlet drifted {error * 1000:.2f} mm from receiving cup (limit 25 mm)')
            if arc['hold_start'] - 1 <= step < arc['return_start'] and abs(tilt - arc['end']) > 5.:
                raise ValueError(f'Shared pour missed holding angle: {tilt:.1f} degrees')
            if final and tilt > 5.:
                raise ValueError(f'Shared pour missed upright staging pose: {tilt:.1f} degrees')
            if record:
                if step == arc['full_tilt_start']:
                    report.setdefault('pour_descent', {})[cid] = dict(
                        initial_gap_m=float(outlet[2] - rim[2]), target_drop_m=arc['clearance'] / 2,
                        planned_drop_m=arc['drops'][-1], stop_deg=arc['stop'])
                report['max_outlet_position_error_m'] = max(report.get('max_outlet_position_error_m', 0.), float(error))
                if final:
                    report.setdefault('pour_return', {})[cid] = dict(tilt_deg=float(tilt), outlet_error_m=float(error),
                        hold_duration_s=float((arc['return_start'] - arc['hold_start']) * model.opt.timestep),
                        forward_reference_s=float(arc['forward_steps'] * model.opt.timestep),
                        return_reference_s=float(.5 * arc['forward_steps'] * model.opt.timestep))
                if step == arc['hold_start'] - 1:
                    report['final_pour_tilt_deg'] = float(tilt)
                    descent = report['pour_descent'][cid]
                    descent['final_gap_m'] = float(outlet[2] - rim[2])
                    descent['measured_drop_m'] = descent['initial_gap_m'] - descent['final_gap_m']
            if arc.get('configuration'):
                left, right = (state.site(name).xmat.reshape(3, 3)[:, 2]
                               for name in ('grasp_center', 'arm2__grasp_center'))
                separation = float(np.rad2deg(np.arccos(np.clip(left @ right, -1., 1.))))
                if arc['configuration'] == 'opposed' and separation < 145.:
                    raise ValueError(f'Shared pouring grippers lost opposition: {separation:.1f} degrees')
                if arc['configuration'] == 'orthogonal' and abs(separation - 90.) > 12.:
                    raise ValueError(f'Shared orthogonal pour: gripper separation {separation:.1f} degrees')
                if arc['configuration'] == 'orthogonal' and path_step >= arc['full_tilt_start'] and 5. <= tilt <= 175.:
                    receiver = right if held[target] == 1 else left
                    opening_xy, receiver_xy = rotation[:2, 2], receiver[:2]
                    norm = np.linalg.norm(opening_xy) * np.linalg.norm(receiver_xy)
                    if norm < 1e-8:
                        raise ValueError('Undefined horizontal pouring direction')
                    reverse_error = float(np.rad2deg(np.arccos(np.clip(-opening_xy @ receiver_xy / norm, -1., 1.))))
                    if reverse_error > 10.:
                        raise ValueError(f'Shared orthogonal pour: separation {separation:.1f}, outlet error {reverse_error:.1f} deg')
                    if record:
                        report['max_pour_gripper_angle_deg'] = max(report.get('max_pour_gripper_angle_deg', 0.), separation)
                        report['max_outlet_heading_error_deg'] = max(report.get('max_outlet_heading_error_deg', 0.), reverse_error)
                if record:
                    report['min_pour_gripper_angle_deg'] = min(
                        report.get('min_pour_gripper_angle_deg', 180.), separation)

        def simulate(state, batch, record, *, pour_section=None):
            wall_start, sim_start = time.monotonic(), state.time
            seqs = [(i, traces[i].get(cid, [])) for i, cid in batch]
            # A staging preview stops both arms at the rendezvous. Hold the
            # earlier finisher until both have arrived, then play the pour suffix.
            first_step = 0
            if pour_section == 'stage':
                seqs = [(i, seq[:pour_arcs[cid]['start']] if cid in pour_arcs else seq)
                        for (i, seq), (_, cid) in zip(seqs, batch)]
            elif pour_section == 'after_stage':
                first_step = pour_arcs[batch[0][1]]['start']
                seqs = [(i, seq[first_step:]) for i, seq in seqs]
            if record:
                for (arm, seq), (_, cid) in zip(seqs, batch):
                    recorded.merge(action_batches[arm, cid], arm, first_step, len(seq))
            owners = body_owner.copy()
            for bid, owner in held.items():
                owners[bid] = owner
            for i, cid in batch:
                if cid in pickups:
                    owners[pickups[cid][1]] = i
            # Fixed and articulated children of a held object move with the payload.
            for body in range(1, model.nbody):
                if owners[body] < 0:
                    owners[body] = owners[model.body_parentid[body]]
            arcs = [(cid, pour_arcs[cid], len(traces[i][cid])) for i, cid in batch if cid in pour_arcs]
            upright = []
            for arm, cid in batch:
                if cid and by_id[cid]['parameters'].get('face_peer_arm'):
                    upright.extend((cid, bid, len(traces[arm][cid])) for bid in held)
            for cid, arc, length in arcs:
                upright.extend(((cid, model.body(arc['target']).id, length),
                                (cid, model.body(arc['source']).id, arc['start'])))
            for local_step in range(max((len(seq) for _, seq in seqs), default=0)):
                step = first_step + local_step
                for i, seq in seqs:
                    if local_step >= len(seq):
                        continue
                    row = seq[local_step]
                    act, dof = arm_ctrl[i], arm_dof[i]
                    state.ctrl[act] = row[:len(act)]
                    state.qfrc_applied[dof] = row[len(act):len(act)+len(dof)]
                    limits = row[-len(act):]
                    model.actuator_forcerange[act, 0] = -limits
                    model.actuator_forcerange[act, 1] = limits
                if record:
                    recorded.sample(model, state)
                mujoco.mj_step(model, state)
                if len(active) == 1:
                    state.qpos[idle_qpos] = idle_pose
                    state.qvel[idle_dofs] = 0.
                for cid, bid, stop in upright:
                    if step >= stop and pour_section != 'stage':
                        continue
                    tilt = float(np.rad2deg(np.arccos(np.clip(state.xmat[bid, 8], -1., 1.))))
                    name = model.body(bid).name
                    if tilt > 5.:
                        reason = f'{cid}: {name} tilted {tilt:.1f} degrees during upright transport'
                        if cid in pour_arcs:
                            raise PourConfigurationFailure(cid, reason)
                        raise ValueError(reason)
                    if record:
                        peaks = report.setdefault('max_upright_tilt_deg', {}).setdefault(cid, {})
                        peaks[name] = max(peaks.get(name, 0.), tilt)
                for cid, arc, length in arcs:
                    if pour_section != 'stage' and arc['start'] <= step < length:
                        try:
                            verify_pour(state, cid, arc, step, step == length-1, record)
                        except ValueError as exc:
                            raise PourConfigurationFailure(cid, str(exc), _earlier_descent_stop(arc, step)) from exc
                contact = state.contact
                a = owners[model.geom_bodyid[contact.geom1]]
                b = owners[model.geom_bodyid[contact.geom2]]
                hits = np.flatnonzero((a >= 0) & (b >= 0) & (a != b))
                if len(hits):
                    event = dict(commands=[cid for _, cid in batch], simulation_time_s=float(state.time),
                                 command_time_s=float(state.time - sim_start), step=step,
                                 preview=not record, contacts=[], payloads={})
                    for hit in hits:
                        g1, g2 = int(contact.geom1[hit]), int(contact.geom2[hit])
                        event['contacts'].append(dict(
                            bodies=[model.body(model.geom_bodyid[g]).name for g in (g1, g2)],
                            geoms=[model.geom(g).name for g in (g1, g2)],
                            distance_m=float(contact.dist[hit]), point_world=contact.pos[hit].tolist()))
                    for _, bid, _ in pickups.values():
                        event['payloads'][model.body(bid).name] = dict(position=state.xpos[bid].tolist(),
                            quaternion_xyzw=state.xquat[bid][[1, 2, 3, 0]].tolist())
                    for _, arc, _ in arcs:
                        event['pour_phase'] = 'tilt' if step >= arc['start'] else 'approach'
                    report.setdefault('interference_events', []).append(event)
                    reason = (f"Cross-arm or payload contact on shared trajectory: "
                              f"commands={event['commands']} t={state.time:.3f}s "
                              f"bodies={event['contacts'][0]['bodies']}")
                    if len(batch) == 1 and arcs:
                        cid, arc, _ = arcs[0]
                        raise PourConfigurationFailure(cid, reason, _earlier_descent_stop(arc, step))
                    raise Interference(reason)
                if record and state.time * fps >= len(frames):
                    mujoco.mj_forward(model, state)
                    labels = [staging_moves.get(cid, cid) if pour_section == 'stage' else cid
                              for _, cid in batch if cid]
                    frames.append(snapshot(state, '+'.join(labels) or 'setup'))
                    if view is not None:
                        if not view.is_running():
                            raise RuntimeError("Viewer closed during execution")
                        view.sync()
                        time.sleep(max(0., state.time - sim_start - (time.monotonic() - wall_start)))
            mujoco.mj_forward(model, state)
            for arm, cid in batch:
                if cid and by_id[cid]['parameters'].get('face_peer_arm'):
                    prefix = 'arm2__' if arm else ''
                    forward = state.site(prefix + 'grasp_center').xmat.reshape(3, 3)[:, 2]
                    direction = (state.xpos[model.body(('' if arm else 'arm2__') + names[1-arm]).id]
                                 - state.xpos[model.body(prefix + names[arm]).id])
                    direction[2] = 0.
                    facing_error = np.rad2deg(np.arccos(np.clip(forward @ direction / np.linalg.norm(direction), -1., 1.)))
                    payload, = (bid for bid, owner in held.items() if owner == arm)
                    upright_error = np.rad2deg(np.arccos(np.clip(state.xmat[payload, 8], -1., 1.)))
                    if max(facing_error, upright_error) > 5.:
                        raise ValueError(f'Receiving pose missed: facing {facing_error:.1f}, upright {upright_error:.1f} degrees')
                    if pour_section == 'stage':
                        # The pouring worker planned against the endpoint from
                        # the receiver candidate. Verify it on the shared clock.
                        expected = exported[cid][2]
                        position_error = np.linalg.norm(state.xpos[payload] - expected['position'])
                        rotation = Rotation.from_matrix(state.xmat[payload].reshape(3, 3))
                        angle_error = np.rad2deg((rotation.inv() * Rotation.from_quat(expected['quaternion_xyzw'])).magnitude())
                        if position_error > .025 or angle_error > 5.:
                            raise ValueError(f'Receiving payload missed rendezvous by {position_error:.3f} m / {angle_error:.1f} degrees')
                    if record:
                        report['receiving_pose'] = dict(command_id=cid, facing_error_deg=float(facing_error),
                                                        upright_error_deg=float(upright_error))
                if cid in placements:
                    bid = placements[cid]
                    origin, rotation = original_poses[bid]
                    error = float(np.linalg.norm(state.xpos[bid] - origin))
                    angle = float(np.rad2deg(Rotation.from_matrix(rotation.T @ state.xmat[bid].reshape(3, 3)).magnitude()))
                    if error > .015 or angle > 5.:
                        raise ValueError(f'{model.body(bid).name} missed pickup pose by {error:.3f} m / {angle:.1f} degrees')
                    if record:
                        report.setdefault('returned_objects', {})[model.body(bid).name] = dict(
                            position_error_m=error, orientation_error_deg=angle)
                if cid in pickups:
                    verify_grip(state, cid)
                if cid in pour_arcs and pour_section != 'stage':
                    try:
                        for pickup_id, (_, bid, _) in pickups.items():
                            if bid in held:
                                verify_grip(state, pickup_id)
                    except ValueError as exc:
                        raise PourConfigurationFailure(cid, str(exc), _earlier_descent_stop(pour_arcs[cid], step)) from exc
        orders = {cid: pour_configuration_order(by_id[cid]['parameters']) for cid in deliveries}
        configurations = {cid: order[0] for cid, order in orders.items()}
        attempts = []
        if configurations:
            report['pour_attempts'] = attempts
        exported = {}
        errors = {}

        def receive_candidate(arm, cid):
            packet = workers.receive(arm)
            if packet['command'] != cid:
                raise ValueError(f"Expected command {cid}, received {packet['command']}")
            traces[arm][cid] = packet['samples']
            action_batches[arm, cid] = packet.get('actions', [])
            errors[cid] = packet['error']
            if packet['arc'] is not None:
                pour_arcs[cid] = packet['arc']
            else:
                pour_arcs.pop(cid, None)
            if packet['pose'] is not None:
                exported[cid] = packet['pose']

        def retry(cid, stop=None):
            arm = cmd_arm[cid]
            params = dict(gripper_configuration=configurations[cid])
            if stop is not None:
                params['descent_stop_deg'] = stop
            channels[arm].send(params)
            receive_candidate(arm, cid)

        def check(batch, *, paired=False):
            for arm, cid in batch:
                if errors[cid]:
                    reason = errors[cid].get('error_message') or errors[cid].get('message') or str(errors[cid])
                    if cid in configurations:
                        stop = errors[cid].get('retry_descent_stop_deg')
                        if stop is None:
                            stop = _earlier_descent_stop(pour_arcs.get(cid), len(traces[arm][cid]))
                        raise PourConfigurationFailure(cid, reason, stop)
                    raise ValueError(f'{cid}: {reason}')
            limits = model.actuator_forcerange.copy()
            try:
                trial = copy(data)
                if paired:
                    simulate(trial, batch, False, pour_section='stage')
                    simulate(trial, [batch[1]], False, pour_section='after_stage')
                else:
                    simulate(trial, batch, False)
            finally:
                model.actuator_forcerange[:] = limits

        def preview(batch):
            _preview_pour_candidates(batch, check, configurations, retry, attempts, float(data.time), orders)

        def execution_groups(batch, paired):
            if paired:
                yield from _validated_pour_sections(batch, check, preview,
                                                    report.setdefault('staging_fallbacks', []))
            else:
                for group in _validated_groups(batch, preview):
                    yield group, None

        def command_sections(batch, paired):
            for group, section in execution_groups(batch, paired):
                if section is None and len(group) == 1 and group[0][1] in staging_moves:
                    yield group, 'stage'
                    yield group, 'after_stage'
                else:
                    yield group, section

        for batch, paired in _pour_preparation_batches(batches, deliveries):
            # The receiving worker has been idle since it delivered its pose.
            # Start both PlaceOn workers only after the shared return has settled.
            for arm, cid in batch:
                if cid in placements:
                    # The payload may settle in the fingers during the dwell.
                    # Plan placement from the accepted shared physical state.
                    prefix = 'arm2__' if arm else ''
                    joints = []
                    for j in range(sources[arm].njnt):
                        name = sources[arm].joint(j).name
                        shared_id = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, prefix + name)
                        joint = data.joint(shared_id) if shared_id >= 0 else data.joint(name)
                        body = model.jnt_bodyid[joint.id]
                        while body and body_owner[body] != arm and body != placements[cid]:
                            body = model.body_parentid[body]
                        if body:
                            joints.append((name, joint.qpos.copy(), joint.qvel.copy()))
                    channels[arm].send(('start_place', cid, joints))
            for arm, cid in batch:
                if cid in pickups:
                    bid = pickups[cid][1]
                    original_poses[bid] = (data.xpos[bid].copy(), data.xmat[bid].reshape(3, 3).copy())
                if cid in deliveries:
                    if paired and errors[deliveries[cid]]:
                        raise ValueError(f'Receiving move failed: {errors[deliveries[cid]]}')
                    channels[arm].send(exported[deliveries[cid]])
                receive_candidate(arm, cid)
            for group, section in command_sections(batch, paired):
                start = float(data.time)
                report['execution_started'] = True
                simulate(data, group, True, pour_section=section)
                for i, cid in group:
                    if section == 'stage' and cid in deliveries:
                        if cid in staging_moves:
                            report['steps'].append(dict(command_id=staging_moves[cid], arm=bindings[i]['arm_name'],
                                                        success=True))
                        continue  # The same worker still owns the tilt, dwell and return.
                    if cid in pickups:
                        held[pickups[cid][1]] = i
                    if cid in placements:
                        del held[placements[cid]]
                    if cid is not None:
                        report['steps'].append(dict(command_id=cid, arm=bindings[i]['arm_name'], success=True))
                    if cid in configurations:
                        attempts.append(dict(configurations={cid: configurations[cid]}, start_s=start,
                                             success=True, error=None))
                    channels[i].send('accepted')
                    if cid in configurations and workers.receive(i) != ('pour_completed', cid):
                        raise RuntimeError(f'Missing completion of pour {cid}')
                labels = [staging_moves.get(cid, cid) if section == 'stage' else cid for _, cid in group if cid]
                report['schedule'].append(dict(commands=labels,
                                               start_s=start, end_s=float(data.time),
                                               **({'pour_section': section} if section else {})))
        workers.finish()
        for cid, (_, bid, _) in pickups.items():
            if bid in held:
                verify_grip(data, cid)
        frames.append(snapshot(data, 'final'))
        trajectory = output / 'trajectories/execution.traj'
        first_robot = next(obj for obj in objects.values() if obj['object_id_in_scene'] in robot_ids)
        initial_joints = frames[0]['scene_driver_joints'][str(first_robot['object_id_in_scene'])].values()
        write_traj(trajectory, scene, frames, initial_joints=initial_joints, fps=fps, pause_seconds=0)
        with (output / 'trajectories/frames.jsonl').open('w', encoding='utf-8') as stream:
            for frame in frames:
                stream.write(json.dumps(frame) + '\n')
        _write(output / 'snapshots/state.json', frames[-1])
        final = json.loads(json.dumps(scene))
        for obj in final['objects']:
            name, oid = obj['object_name_in_scene'], str(obj['object_id_in_scene'])
            if oid in frames[-1]['scene_driver_joints']:
                component(obj, 'RobotDriver')['now_joint_positions_rad'] = frames[-1]['scene_driver_joints'][oid]
            transform = component(obj, 'Transform')
            if name in body_tracks and transform.get('parent') is None:
                transform.update(frames[-1]['objects'][name])
        _write(output / 'snapshots/final_scene.json', final)
        report.update(trajectory_file=str(trajectory), final_scene_file='snapshots/final_scene.json')
        report.update(success=True, status='success')
        from demo.codegen import export_run
        export_run(output, report, task, scene, recorded, model, data, shared_xml,
                   cameras=True, dual=True, **options)
    except Exception as exc:
        if isinstance(exc, PourConfigurationFailure):
            report['failed_pour_command'] = exc.command_id
        report.update(status='error', error={'message': str(exc), 'type': type(exc).__name__})
        if isinstance(exc, CandidateFailure):
            report['error'].update(exc.error, message=str(exc))
            if exc.error.get('failed_pour_command'):
                report['failed_pour_command'] = exc.error['failed_pour_command']
        print(f'error|双臂任务|{exc}', flush=True)
    finally:
        workers.close()
        from demo.run_demo import _write_json
        _write_json(output / 'summary.json', report)
        if view is not None:
            try:
                while report['success'] and view.is_running():
                    view.sync()
                    time.sleep(1 / 30)
            finally:
                view.close()
    return report
