"""Place a held object and withdraw after release."""
import numpy as np

from demo.interaction.carrying_safety import put_payload_contacts


class PlaceOn:
    def __init__(self, command):
        self.parameters = command['parameters']
        target = {'target': self.parameters['target']}
        self.pickup_id = self.parameters.get('return_to_pickup')
        if self.pickup_id:
            self.steps = [
                {**command, 'command_id': f"{command['command_id']}.{phase}", 'skill_name': skill,
                 'parameters': params} for phase, skill, params in (
                    ('approach', 'move_to', {'target': 'end_effector'}),
                    ('lower', 'move_to', {'target': 'end_effector'}),
                    ('release', 'release', {**target, 'settle_time': .35}),
                    ('withdraw', 'move_to', {'target': 'end_effector'}))]
            return
        self.steps = [
            {**command, 'command_id': f"{command['command_id']}.{phase}",
             'skill_name': phase, 'parameters': dict(params)}
            for phase, params in (('approach', target), ('put', self.parameters), ('retreat', target))
        ]

    def return_motion(self, executor, command, row):
        from demo.interaction.object_library import rigid_pose
        from skills.atomic_action.motion.common.interaction import pose_request

        phase = command['command_id'].rsplit('.', 1)[1]
        name = self.object_name
        backend = executor.backend
        if phase != 'withdraw' and (backend.gripper_controller.held_name != name
                                     or not backend.gripper_controller.get_state()['holding']):
            raise ValueError(f'PlaceOn requires a secure grasp of {name}')
        if phase == 'approach':
            target = dict(type='joint', joint_positions=self.lift_joints)
            motion = dict(path_type='joint', phase='transit')
        else:
            tool = np.eye(4)
            if phase == 'lower':
                pose = executor.kinematics.forward(backend.get_joint_positions())
                tool[:3, :3], tool[:3, 3] = pose['rotation_matrix'], pose['position']
                actual = backend.get_state()['objects'][name]
                tool = (rigid_pose(**self.original_pose) @ np.linalg.inv(rigid_pose(**actual)) @ tool)
                # Release just above the measured support and let gravity seat the object.
                tool[2, 3] += .004
            else:
                if backend.gripper_controller.held_name is not None:
                    raise ValueError(f'PlaceOn could not release {name}')
                pregrasp = executor.kinematics.forward(self.pregrasp_joints)
                tool[:3, 3] = pregrasp['position']
                tool[:3, :3] = pregrasp['rotation_matrix']
            target = pose_request(tool)
            motion = dict(path_type='linear', path_constraint='hard', phase='transit')
        result = executor.execute_motion(dict(target=target, motion=motion))
        row.update(result)
        return row

    def descent_validator(self, resources, kin, checker, *, start=None):
        clearance = resources.scene['move_defaults']['constraints']['safety_distance']
        from skills.atomic_action.motion.common.utils.validation import validate_move_request
        from kinematics import IKError
        from planning.common.errors import PlanningError
        from planning.planners.collision_free_planner import CollisionFreePlanner
        from planning.planners.direct_planner import DirectPlanner

        def validate(q, candidate):
            with put_payload_contacts(checker, self.parameters['target']):
                linear = validate_descent(kin, checker, q, candidate, clearance)
            if linear['success']:
                return linear
            goal = np.asarray(candidate['world_from_control'])
            try:
                starts = [start] if start is not None else kin.solve_all(
                    dict(position=goal[:3, 3] + [0., 0., .05], rotation_matrix=goal[:3, :3]),
                    seed=q, max_solutions=8).solutions
            except IKError:
                return linear
            request = validate_move_request({**resources.scene['move_defaults'],
                'target': dict(type='joint', joint_positions=list(q)),
                'motion': dict(path_type='joint', path_constraint='soft', phase='contact')})
            failures = [linear]
            with put_payload_contacts(checker, self.parameters['target']):
                for method, planner in [('joint', DirectPlanner(collision_checker=checker, joint_limits=kin.limits)),
                                        ('rrt', CollisionFreePlanner(collision_checker=checker, joint_limits=kin.limits,
                                                                     kinematics=kin))]:
                    for pre in starts:
                        path = dict(path_type='joint', start=pre, goal=q, joint_waypoints=np.vstack([pre, q]))
                        try:
                            planner.plan(path, request, dict(current_joint_state=pre))
                            return dict(success=True, path_method=method)
                        except PlanningError as exc:
                            failures.append(dict(path_method=method, reason=str(exc)))
            return dict(success=False, reason='no_place_path', attempts=failures)
        return validate

def validate_descent(kin, checker, joints, candidate, clearance):
    """Trace the vertical insertion in reverse from the exact candidate IK branch."""
    from kinematics import IKError
    goal = np.asarray(candidate['world_from_control'])
    path = [joints]
    try:
        for dz in np.linspace(.005, .05, 10):
            pose = dict(position=goal[:3, 3] + [0., 0., dz], rotation_matrix=goal[:3, :3])
            result = kin.solve_one(pose, seed=path[-1], policy='continuous', max_joint_step=.35)
            if np.max(np.abs(result.solution - np.asarray(path[-1]))) > .35:
                return dict(success=False, reason='drawer_descent_joint_jump')
            path.append(result.solution)
    except IKError as exc:
        return dict(success=False, reason='drawer_descent_ik', message=str(exc))
    hit = checker.check_path(path[::-1], resolution=.01, safety_distance=clearance)
    return dict(success=not hit.in_collision, reason='drawer_descent', contacts=list(hit.contacts))
