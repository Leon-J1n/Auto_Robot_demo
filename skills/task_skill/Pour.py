"""Position two held containers, then tilt, hold and return the pouring container."""
from demo.interaction.object_library import scene_object_by_id
from skills.atomic_skill.pour import pour_hold_time_s, pour_speed_deg_s


class Pour:
    def __init__(self, command, scene):
        params = dict(command['parameters'])
        params['pour_speed_deg_s'] = pour_speed_deg_s(params)
        params['pour_hold_time_s'] = pour_hold_time_s(params)
        pouring_arm = command.get('pouring_arm')
        receiving_arm = command.get('receiving_arm')
        if pouring_arm not in ('arm1', 'arm2'):
            raise ValueError('Pour.pouring_arm must identify the pouring arm (arm1 or arm2)')
        if receiving_arm not in ('arm1', 'arm2'):
            raise ValueError('Pour.receiving_arm must identify the receiving arm (arm1 or arm2)')
        if pouring_arm == receiving_arm:
            raise ValueError('Pour.pouring_arm and Pour.receiving_arm must identify different arms')
        source = scene_object_by_id(scene, params.pop('source'))
        target = scene_object_by_id(scene, params.pop('target'))
        if source is target:
            raise ValueError('Pour requires two distinct scene objects')

        cid = command['command_id']
        receive = f'{cid}.receive'
        stage = f'{cid}.stage'
        tilt = f'{cid}.tilt'
        dependencies = command.get('depends_on', [])
        distance = params.pop('receive_distance_m', .26)
        self.steps = [
            dict(command_id=receive, arm=receiving_arm, depends_on=dependencies,
                 skill_name='move_to', parameters=dict(target='end_effector', face_peer_arm=True,
                                                       distance_m=distance)),
            dict(command_id=stage, arm=pouring_arm, depends_on=dependencies,
                 skill_name='move_to', parameters=dict(target='pour_staging')),
            dict(command_id=tilt, arm=pouring_arm, depends_on=[receive, stage], skill_name='pour',
                 parameters={'clearance_m': .17, **params, 'opening_geometry': 'aabb_top',
                             'source': source['object_name_in_scene'], 'target': target['object_name_in_scene'],
                             'target_pose_from': receive, 'staging_pose_from': stage}),
        ]
        self.completion_ids = [tilt]
