from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest
from scipy.spatial.transform import Rotation

from demo.interaction import vlm_grasp as vg


META = {'geometric_properties': {'AABB': [3., 1., 2., -2., 1., 0.]}}
OBJ = {'object_id_in_scene': 12, 'object_name_in_scene': 'Basket', 'components': [
    {'component_type': 'MetadataRef', 'properties': {'type': 'model', 'object_id': 12}},
    {'component_type': 'Transform', 'properties': {'scale': [.5, 1., 2.]}},
]}
HEIGHTS = [-.02, -.01, 0., .01, .02, .03, .04, .05]


def estimate(world):
    return {'world_point': dict(zip('xyz', world)), 'point_type': 'place'}


@pytest.mark.parametrize('xy,inside', [
    ((.6, -1.6), True), ((1.4, 1.6), True),
    ((.599, 0), False), ((1.401, 0), False), ((1., -1.601), False), ((1., 1.601), False),
])
def test_central_80_percent_in_scaled_rotated_target_frame(xy, inside):
    bounds = vg._placement_bounds(META, OBJ)
    rotation = Rotation.from_euler('xyz', [30, 0, 90], degrees=True)
    pose = {'position': [3, 4, 5], 'quaternion_xyzw': rotation.as_quat()}
    measured = rotation.apply([*xy, .75]) + pose['position']
    point = estimate(measured)
    if not inside:
        with pytest.raises(vg.GraspResolutionError, match='80%'):
            vg._check_placement_xy(point, pose, bounds)
        return
    vg._check_placement_xy(point, pose, bounds)
    vg._anchor_to_aabb_top(point, pose, bounds)
    np.testing.assert_allclose(list(point['world_point'].values()),
                               [*measured[:2], 5 + 2 * .5 + 2 * np.cos(np.pi / 6)])
    np.testing.assert_allclose(list(point['rgbd_world_point'].values()), measured)


@pytest.mark.parametrize('global_candidate', [True, False])
def test_outside_primary_point_uses_valid_depth_fallback(global_candidate):
    pose = {'position': [0, 0, 0], 'quaternion_xyzw': [0, 0, 0, 1]}
    board, backend, estimator = Mock(), Mock(), Mock()
    board.require_pose.return_value = pose
    board.model.return_value = META
    board.visual_place_evidence.return_value = None
    def remember(name, grasp, evidence):
        board.visual_place_evidence.return_value = evidence
    board.remember_visual_place.side_effect = remember
    from dataclasses import make_dataclass
    backend.get_camera_frame.return_value = make_dataclass('Frame', ['depth'])(np.ones((2, 2)))
    backend.camera_body_labels.return_value = np.full((2, 2), 12)
    backend.object_ids = {'Basket': 12}
    resolver = vg.VLMGraspResolver(Mock(), board, backend, estimator=estimator,
        visual_targets=[{'target_id': 12, 'point_type': 'place', 'place_cycle_id': '6'}],
        command_point_types={'6': 'place'}, command_place_cycles={'6': '6'})
    resolver.operation_ids = {'6': '6'}
    resolver.set_command_context('6')
    outside = estimate([1.48, 0, .4])
    estimator.estimate_frame.return_value = outside
    fallback = dict(estimate([1., 0, .5]), placement_center_fallback={'used': True})
    resources = SimpleNamespace(scene={'objects': [OBJ]})
    with (patch('demo.interaction.global_perception.current_candidate',
                return_value=outside if global_candidate else None),
          patch.object(vg, '_target_crop', side_effect=lambda frame, *_: (frame, (0, 0))),
          patch.object(resolver, '_center_estimates', return_value=[fallback]),
          patch.object(vg, 'control_from_grasp_frame', return_value=np.eye(4))):
        resolved = resolver.resolve(12, resources, {'gripper': {'holding': True, 'object_id': 'Apple'}})
    assert estimator.estimate_frame.call_count == int(not global_candidate)
    assert resolved['visual_estimate']['placement_center_fallback']['trigger'] == 'outside_inner_aabb'
    assert [c['placement_height_offset_m'] for c in resolved['candidates']] == HEIGHTS
    positions = np.asarray([c['world_from_grasp'] for c in resolved['candidates']])[:, :3, 3]
    np.testing.assert_allclose(positions, [[1., 0., 2. + h] for h in HEIGHTS])
