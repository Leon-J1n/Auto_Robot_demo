"""Global observations must preserve operation identity and scene validity."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from skills.atomic_action.perception.vlm_estimate.estimator import VLMPointEstimator
from demo.interaction.global_perception import current_candidate, prepare
from demo.interaction.vlm_grasp import VLMGraspResolver
from sensors.camera import CameraFrame, CameraIntrinsics, CameraPose
from demo.interaction.object_library import GraspResolutionError
from demo.interaction.relative_placement import validate_relative_point
from execution.runtime.state import TargetBlackboard


class GlobalPerceptionTests(unittest.TestCase):
    def test_batch_projects_visible_operations_and_skips_occluded(self):
        estimator = VLMPointEstimator.__new__(VLMPointEstimator)
        estimator._request_image = Mock(return_value=(
            '{"2":{"x":0.5,"y":0.5},"6":null,"13":{"x":1,"y":0.5}}', 2.))
        frame = SimpleNamespace(rgb=np.zeros((3, 3, 3), dtype=np.uint8),
            depth=np.ones((3, 3)), intrinsics=SimpleNamespace(fx=1., fy=1., cx=1., cy=1.),
            camera_pose=SimpleNamespace(position=np.zeros(3), rotation_matrix=np.eye(3)),
            camera_id='global', sequence=1, timestamp=0.)
        operations = [dict(command_id=key, point_type='place') for key in ('2', '6', '13')]
        estimates = estimator.estimate_operations(frame, operations)
        self.assertEqual(set(estimates), {'2', '13'})
        self.assertEqual(estimates['13']['world_point'], dict(x=1., y=0., z=-1.))
        self.assertEqual(estimates['2']['observation_source'], 'global_preobservation')
        estimator._request_image.assert_called_once()

    def test_visible_place_retries_on_original_frame_then_uses_world_aabb(self):
        frame = CameraFrame("global", 0., 7, np.zeros((9, 9, 3), np.uint8),
                            np.ones((9, 9)), CameraIntrinsics(9, 9, 1., 1., 4., 4.),
                            CameraPose(np.zeros(3), np.eye(3), np.array([1., 0., 0., 0.])))
        estimator = VLMPointEstimator.__new__(VLMPointEstimator)
        scene = {"objects": [{"object_id_in_scene": 1, "object_name_in_scene": "Tray", "components": [
            dict(component_type='MetadataRef', properties=dict(type='model', object_id=2)),
            dict(component_type='Transform', properties=dict(scale=[2., 1., 1.]))]}]}
        commands = [dict(command_id="1", skill_name="put", parameters={"target": 1})]
        for succeeds in (True, False):
            with self.subTest(succeeds=succeeds):
                resolver = Mock(handle_links={}, grasp_attempts={}, estimator=estimator)
                resolver.blackboard.objects = {}
                resolver.blackboard.operation_candidates = {}
                resolver.blackboard.require_pose.return_value = {
                    "position": [0., 0., -1.], "quaternion_xyzw": [0., 2**-.5, 0., 2**-.5]}
                resolver.blackboard.model.return_value = {'geometric_properties': {
                    'AABB': [.04, 0., .02, -.02, .01, -.01]}}
                resolver.backend.get_camera_frame.return_value = frame
                resolver.backend.camera_body_labels.return_value = np.ones((9, 9), dtype=int)
                resolver.backend.object_ids = {"Tray": 1}
                resolver._visual_target.return_value = {"camera_id": "global"}
                resolver._restore_crop_pixel = VLMGraspResolver._restore_crop_pixel
                replies = ["invalid", "```json\n{\"1\":{\"x\":0.5,\"y\":0.5}}\n```"] if succeeds else ["invalid", "{}", "{}"]
                estimator._request_image = Mock(side_effect=[(reply, 0.) for reply in replies])
                result = prepare(resolver, commands, SimpleNamespace(scene=scene))
                resolver.backend.get_camera_frame.assert_called_once_with("global")
                self.assertEqual(result["status"], "ready")
                self.assertEqual(result["missing"], {})
                self.assertEqual(estimator._request_image.call_count, 2 if succeeds else 3)
                estimate = resolver.blackboard.operation_candidates["1"]["estimate"]
                if succeeds:
                    resolver.blackboard.model.assert_not_called()
                else:
                    np.testing.assert_allclose([estimate['world_point'][axis] for axis in 'xyz'],
                                               [0., 0., -.99], atol=1e-12)
                    self.assertEqual(estimate['placement_height_candidates_m'], [0.])

    def test_place_replan_keeps_fallback_at_world_z_offset(self):
        board, client, backend = TargetBlackboard(), Mock(base_url='local', uid=0), Mock()
        client.get_model.return_value = {'geometric_properties': {'AABB': [.4, .3, .04]}}
        obj = dict(object_id_in_scene=1, object_name_in_scene='Tray', components=[
            dict(component_type='MetadataRef', properties=dict(type='model', object_id=2))])
        resources = SimpleNamespace(scene={'objects': [obj]})
        resolver = VLMGraspResolver(client, board, backend, estimator=Mock(),
            visual_targets=[dict(target_id=1, point_type='place', place_cycle_id='put')],
            command_point_types={'put': 'place'})
        resolver.operation_ids = {'put': 'put'}
        resolver.set_command_context('put')
        board.operation_candidates['put'] = dict(status='available', target='Tray',
            estimate=dict(position_source='target_aabb_center_plus_50mm'))
        state = dict(objects={'Tray': dict(position=[1., 2., .6], quaternion_xyzw=[0., 0., 0., 1.])},
                     gripper=dict(holding=True, object_id='Cube'))
        with patch('demo.interaction.vlm_grasp.control_from_grasp_frame', return_value=np.eye(4)):
            for i, preflight in enumerate((True, False, False)):
                state['objects']['Tray'].update(position=[1. + i, 2., .6],
                                               quaternion_xyzw=[0., 2**-.5, 0., 2**-.5] if i == 2 else [0., 0., 0., 1.])
                result = resolver.resolve(1, resources, state, preflight=preflight)
                candidate, = result['candidates']
                np.testing.assert_allclose(np.asarray(candidate['world_from_grasp'])[:3, 3], [1. + i, 2., .65])
        backend.get_camera_frame.assert_not_called()

    def test_side_grasps_use_scaled_rotated_box_center_without_vlm(self):
        for semantic in ('Mug', 'bottle'):
            with self.subTest(semantic=semantic):
                def component(kind, **properties):
                    return dict(component_type=kind, properties=properties)

                obj = dict(object_id_in_scene=10, object_name_in_scene=semantic, components=[
                    component('Semantic', semantic_name=semantic),
                    component('Transform', scale=[2., 1., 1.]),
                    component('MetadataRef', type='model', object_id=14)])
                resources = SimpleNamespace(scene={'objects': [obj]}, robot_object={
                    'components': [component('Transform', quaternion_xyzw=[0., 0., 2**-.5, 2**-.5])]})
                board, backend, estimator = Mock(), Mock(), Mock()
                board.require_pose.return_value = dict(position=[1., 2., 3.],
                    quaternion_xyzw=[0., 0., 2**-.5, 2**-.5])
                board.model.return_value = {'geometric_properties': {'AABB': [2, 0, 2, 0, 4, 0]}}
                board.grasp_pose.return_value = None
                resolver = VLMGraspResolver(None, board, backend, target_id=10, estimator=estimator)
                cmd = dict(command_id='1', skill_name='pick', parameters={'target': 10})
                self.assertEqual(prepare(resolver, [cmd], resources)['requested'], 0)
                with patch('demo.interaction.vlm_grasp.control_from_grasp_frame', return_value=np.eye(4)):
                    resolved = resolver.resolve(10, resources, {})
                for candidate in resolved['candidates']:
                    pose = np.asarray(candidate['world_from_grasp'])
                    np.testing.assert_allclose(pose[:3, 3], [0., 4., 5.], atol=1e-12)
                    np.testing.assert_allclose(pose[2, 1], 0., atol=1e-12)
                    np.testing.assert_allclose(pose[:3, 2], [0., 1., 0.], atol=1e-12)
                    self.assertAlmostEqual(np.linalg.det(pose[:3, :3]), 1.)
                self.assertFalse(estimator.mock_calls)

    def test_candidate_invalidates_when_reference_moves(self):
        pose = dict(position=[0., 0., 0.], quaternion_xyzw=[0., 0., 0., 1.])
        entry = dict(status='available', target='Tray', anchor='Tray', support_body_id=2,
                     estimate=dict(world_point=dict(x=0., y=0., z=0.)))
        resolver = SimpleNamespace(operation_id='13',
            blackboard=SimpleNamespace(operation_candidates={'13': entry}),
            backend=SimpleNamespace(object_ids={'Tray': 1}), observed_objects={'Tray': pose})
        state = dict(objects={'Tray': deepcopy(pose)}, gripper={})
        state['objects']['Tray']['position'][0] = .01
        self.assertIsNone(current_candidate(resolver, state))
        self.assertEqual(entry['status'], 'scene_changed')

    def test_horizontal_region_rejects_robot_depth_above_support(self):
        region = dict(relation='behind', region_center_world=[0., 0., .7],
            boundary_point_world=[.05, 0., .72], direction_world=[-1., 0., 0.],
            region_radius_m=.02)
        validate_relative_point(dict(world_point=dict(x=0., y=0., z=.7)), region)
        with self.assertRaises(GraspResolutionError):
            validate_relative_point(dict(world_point=dict(x=0., y=0., z=1.)), region)


if __name__ == '__main__':
    unittest.main()
