from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from demo.interaction import vlm_grasp, wrist_refinement


@pytest.mark.parametrize(('method', 'origin', 'expected'), [
    ('handle', (30, 20), {'x': 34, 'y': 25}),
    ('vertical_aabb', None, {'x': 4, 'y': 5}),
])
def test_fresh_wrist_result_reaches_validation(monkeypatch, method, origin, expected):
    resolver = vlm_grasp.VLMGraspResolver.__new__(vlm_grasp.VLMGraspResolver)
    resolver.operation_id = None
    resolver.grasp_attempts = {}
    resolver.point_type = 'grasp'
    resolver._visual_target = Mock(return_value={'target_description': 'handle'})
    resolver.blackboard = Mock()
    resolver.blackboard.grasp_pose.return_value = np.eye(4)
    resolver.blackboard.model.return_value = {'geometric_properties': {'AABB': [1, 1, 1]}}
    resolver.backend = Mock()
    resolver.client = resolver.estimator = Mock()
    resolver.select_approach = Mock(side_effect=lambda refined, *a, **kw: refined)
    resolver.remember_selection = Mock()
    monkeypatch.setattr(vlm_grasp, '_target_crop', lambda frame, *_: (frame, origin))
    monkeypatch.setattr(wrist_refinement, 'coarse_point_projection', lambda *_: {})
    estimate = {'world_point': {'x': .1, 'y': .2, 'z': .3}, 'pixel': {'x': 4, 'y': 5}}
    frame = SimpleNamespace(camera_id='wrist', sequence=1, timestamp=0.)
    monkeypatch.setattr(vlm_grasp, 'locate', lambda *a, **kw:
                        (resolver._restore_crop_pixel(estimate, origin), frame))
    resolved = {'target_id': 9, 'target_name': 'Target', 'model_id': 25, 'selected': {},
                'visual_estimate': {'grasp_estimation_method': method},
                'control_from_grasp': np.eye(4), 'contact_validation_deferred': True}
    result = resolver.refine_after_approach(resolved, SimpleNamespace(scene={}), {}, None, None)
    assert result['visual_estimate']['wrist_refinement']['status'] == 'validated'
    assert result['visual_estimate']['pixel'] == expected
    assert estimate['pixel'] == {'x': 4, 'y': 5}
    resolver.remember_selection.assert_called_once_with(result)
