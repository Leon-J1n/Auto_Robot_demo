"""Approach and grasp an object, then lift it by the requested distance."""
import numpy as np

from kinematics import IKError


class PickUp:
    def __init__(self, command):
        pick = dict(command['parameters'])
        self.distance = pick.pop('distance', 0.05)
        if isinstance(self.distance, bool) or not np.isfinite(self.distance) or self.distance <= 0:
            raise ValueError('PickUp requires a positive lift distance in metres')
        self.steps = [
            {**command, 'command_id': f"{command['command_id']}.{phase}",
             'skill_name': phase, 'parameters': params}
            for phase, params in (('approach', {'target': pick['target']}), ('pick', pick),
                                  ('lift_up', {'distance': self.distance}))
        ]

    def lift_validator(self, kin):
        def validate(q, candidate):
            pose = np.asarray(candidate['world_from_control'])
            seed = q
            try:
                for height in np.linspace(0., self.distance, int(np.ceil(self.distance / .005)) + 1)[1:]:
                    seed = kin.solve_one(dict(position=pose[:3, 3] + [0., 0., height],
                                              rotation_matrix=pose[:3, :3]), seed=seed,
                                         policy='continuous', max_joint_step=.35).solution
            except IKError as exc:
                return dict(success=False, reason='pickup_lift_ik', message=str(exc))
            return dict(success=True, lift_distance_m=self.distance)
        return validate
