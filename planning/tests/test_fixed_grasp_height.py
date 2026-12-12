"""Fixed downward grasp poses through the visual resolver."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from scipy.spatial.transform import Rotation

from demo.error_messages import user_error
from demo.interaction.object_library import GraspResolutionError
from demo.interaction.vlm_grasp import VLMGraspResolver
from execution.runtime.state import TargetBlackboard
from kinematics import IKError


class FixedGraspHeightTests(unittest.TestCase):
    def resolve(self, dimensions, rotation=(0, 0, 0, 1), scale=(1, 1, 1)):
        client = Mock(base_url='local', uid=0)
        client.get_model.return_value = {'geometric_properties': {'AABB': dimensions}}
        resolver = VLMGraspResolver(client, TargetBlackboard(), SimpleNamespace(), target_id=10, estimator=Mock())
        obj = dict(object_id_in_scene=10, object_name_in_scene='Apple', components=[
            dict(component_type='MetadataRef', properties=dict(type='model', object_id=1)),
            dict(component_type='Transform', properties=dict(scale=scale))])
        resources = SimpleNamespace(scene={'objects': [obj]})
        state = dict(objects={'Apple': dict(position=[0, 0, .6], quaternion_xyzw=rotation)}, joints=np.zeros(6))
        estimate = dict(world_point=dict(x=.003, y=-.002, z=.65), axis_status='valid', long_axis_world=[1, 0, 0])
        with patch('demo.interaction.vlm_grasp.locate', return_value=(estimate, None)), patch(
                'demo.interaction.vlm_grasp.control_from_grasp_frame', return_value=np.eye(4)):
            result = resolver.resolve(10, resources, state)
        return resolver, result, resources, state

    def test_heights_and_yaw_variants(self):
        for height, expected in ((.010, .615), (.020, .610), (.030, .605),
                                 (.040, .600), (.049, .5955), (.050, .595),
                                 (.051, .5955), (.080, .610)):
            with self.subTest(height=height):
                _, result, _, _ = self.resolve([.05, .04, height])
                self.assertEqual(len(result['candidates']), 2)
                self.assertAlmostEqual(result['visual_estimate']['grasp_depth_from_top_m'],
                                       .6 + height / 2 - expected)
                for candidate in result['candidates']:
                    np.testing.assert_allclose(np.asarray(candidate['world_from_grasp'])[:3, 3],
                                               [.003, -.002, expected])

    def test_scaled_rotated_offset_bounds(self):
        _, result, _, _ = self.resolve([.04, -.01, .02, -.02, .01, -.01],
                                        Rotation.from_euler('y', 90, degrees=True).as_quat(), (2, 1, 1))
        np.testing.assert_allclose(result['visual_estimate']['grasp_aabb_z_limits_m'], [.52, .62])
        self.assertAlmostEqual(result['candidates'][0]['world_from_grasp'][2][3], .59)

    def test_wrist_updates_xy_and_uses_live_box_height(self):
        resolver, result, resources, state = self.resolve([.05, .04, .04])
        choice = resolver.select_approach(result, SimpleNamespace())
        resolver.remember_selection(choice)
        state['objects']['Apple']['position'][2] += .005
        wrist = dict(world_point=dict(x=.009, y=.004, z=.670))
        frame = SimpleNamespace(camera_id='wrist', sequence=2, timestamp=1.)
        with patch('demo.interaction.vlm_grasp.locate', return_value=(wrist, frame)), patch(
                'demo.interaction.wrist_refinement.coarse_point_projection', return_value=[1, 2]):
            refined = resolver.refine_after_approach(choice, resources, state, None, SimpleNamespace())
        self.assertEqual(len(refined['candidates']), 1)
        np.testing.assert_allclose(np.asarray(refined['selected']['world_from_grasp'])[:3, 3], [.009, .004, .605])

    def test_fixed_pose_failure_and_downstream_failure(self):
        resolver, result, _, _ = self.resolve([.05, .04, .04])
        kin, checker = Mock(), Mock()
        kin.forward.return_value = {'position': np.zeros(3)}
        kin.solve_all.side_effect = IKError('unreachable')
        with self.assertRaises(GraspResolutionError) as failure:
            resolver.select(result, kin, checker, np.zeros(6))
        self.assertEqual(user_error(failure.exception.details), ('目标位置', '目标抓取位姿不可行。'))
        self.assertEqual(kin.solve_all.call_count, 2)
        self.assertEqual(failure.exception.details['cause_code'], 'TARGET_POSE_UNREACHABLE')

        kin.solve_all.side_effect = None
        kin.solve_all.return_value = SimpleNamespace(solutions=[np.zeros(6)], solver='test')
        checker.check.return_value = SimpleNamespace(in_collision=False)
        with patch('demo.interaction.vlm_grasp.validate_depth_candidate', return_value={'success': True}):
            with self.assertRaises(GraspResolutionError) as failure:
                resolver.select(result, kin, checker, np.zeros(6),
                                candidate_validator=lambda *_: dict(success=False, phase='put', reason='collision'))
        self.assertEqual(failure.exception.details['error_code'], 'GRASP_PRECHECK_FAILED')
        self.assertEqual(failure.exception.details['rejected'][0]['phase'], 'put')
