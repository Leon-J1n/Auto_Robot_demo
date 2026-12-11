"""Place a held object and withdraw after release."""
import numpy as np

from demo.interaction.carrying_safety import put_payload_contacts


class PlaceOn:
    def __init__(self, command):
        self.parameters = command['parameters']
        target = {'target': self.parameters['target']}
        self.steps = [
            {**command, 'command_id': f"{command['command_id']}.{phase}",
             'skill_name': phase, 'parameters': dict(params)}
            for phase, params in (('approach', target), ('put', self.parameters), ('retreat', target))
        ]

    def descent_validator(self, resources, kin, checker, *, start=None):
        clearance = resources.scene['move_defaults']['constraints']['safety_distance']
        from skills.atomic_action.motion.common.utils.validation import validate_move_request
        from kinematics import IKError
        from planning.common.errors import PlanningError
        from planning.planners.collision_free_planner import CollisionFreePlanner
        from planning.planners.direct_planner import DirectPlanner

        def validate(q, candidate):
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
            with put_payload_contacts(checker):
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
    with put_payload_contacts(checker):
        hit = checker.check_path(path[::-1], resolution=.01, safety_distance=clearance)
    return dict(success=not hit.in_collision, reason='drawer_descent', contacts=list(hit.contacts))
