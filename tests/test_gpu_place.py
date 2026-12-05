"""A cached approach must not commit the GPU release to its old height."""
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from atomic_skill.put import DemoInteractionPut
from demo.interaction.object_library import GraspResolutionError
from demo.interaction.vlm_grasp import VLMGraspResolver


def place_adapter():
    pose = np.eye(4)
    pose[2, 3] = .98
    resolver = VLMGraspResolver.__new__(VLMGraspResolver)
    resolver.remember_selection = Mock()
    resolver.resolve = Mock(return_value={
        'target_id': 1, 'control_from_grasp': np.eye(4).tolist(),
        'visual_estimate': {'placement_height_offset_m': -.02, 'placement_height_selected': True,
                            'placement_height_candidates_m': [-.03, -.02, -.01]},
        'candidates': [{'grasp_index': 0, 'placement_height_offset_m': -.02,
                        'world_from_grasp': pose.tolist(), 'world_from_control': pose.tolist()}]})
    return DemoInteractionPut(resolver, None, None, SimpleNamespace(), None)


@pytest.mark.parametrize('fallback', [False, True])
def test_release_request_uses_the_gpu_selected_pose(fallback):
    calls = []
    def plan(request):
        path = request['motion']['path_type']
        calls.append(path)
        if fallback and path == 'linear':
            return {'success': False, 'error': {'failed_stage': 'planning', 'recoverable': True}}
        key = 'linear_target_batch' if path == 'linear' else 'pose_target_batch'
        return {'success': True, 'trajectory': {'waypoints': [[0.] * 6],
                'diagnostics': {key: {'selected_index': 2}}}}
    adapter = place_adapter()
    parts, selected = adapter.prepare({'target': {'type': 'object', 'target_id': 1}},
                                      {'joints': [0.] * 6}, plan_candidate=plan)
    assert calls == (['linear', 'joint'] if fallback else ['linear'])
    assert selected['selected']['placement_height_offset_m'] == -.01
    assert parts[0]['request']['target']['position']['z'] == pytest.approx(.99)
    assert not any('target_offsets' in k or 'target_candidates' in k
                   for k in parts[0]['request']['strategy_params'])
    adapter.resolver.remember_selection.assert_called_once_with(selected)


def test_fatal_planner_failure_stops_before_next_candidate_or_release():
    plan = Mock(return_value={'success': False, 'error': {
        'failed_stage': 'planning', 'recoverable': False, 'error_message': 'worker unavailable'}})
    adapter = place_adapter()
    with pytest.raises(GraspResolutionError, match='worker unavailable'):
        adapter.prepare({'target': {'type': 'object', 'target_id': 1}},
                        {'joints': [0.] * 6}, plan_candidate=plan)
    plan.assert_called_once()
    adapter.resolver.remember_selection.assert_not_called()
