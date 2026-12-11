"""Planning density affects IK work, independently of collision/execution rates."""
from types import SimpleNamespace
from unittest.mock import patch
import numpy as np
from skills.atomic_action.motion.common.strategies import LinearMove
from skills.atomic_action.motion.common.utils.validation import validate_move_request
from kinematics.core.contracts import IKResult
from execution.config import linear_sampling_settings, load_global_config
from execution.resources.resolver import apply_default_scene_settings
from planning.planners.direct_planner import DirectPlanner


def test_sampling_reduces_ik_calls_and_keeps_endpoint():
    counts = []
    for step in (.02, .05):
        calls = []
        def solve(pose, *, seed, **kwargs):
            calls.append(pose)
            return IKResult(solutions=[np.asarray(pose['position'])])
        request = validate_move_request({'target': {'type': 'pose', 'position': {'x': .3, 'y': 0., 'z': 0.}},
            'constraints': {'avoid_collision': False}, 'strategy_params': {'cartesian_step': step}})
        path = LinearMove(kinematics=SimpleNamespace(solve_one=solve)).build_path_request(request,
            {'current_joint_state': np.zeros(3), 'current_pose': {'position': np.zeros(3), 'quaternion_wxyz': [1,0,0,0]}})
        counts.append(len(calls))
        np.testing.assert_allclose(path['goal'], [.3,0,0])
    assert counts == [15, 6]


def test_coarser_knots_keep_collision_resolution():
    requests = []
    checker = SimpleNamespace(check=lambda *a, **kw: SimpleNamespace(in_collision=False),
        check_path=lambda points, **kw: (requests.append(kw) or SimpleNamespace(in_collision=False)))
    planner = DirectPlanner(collision_checker=checker, joint_limits=[[-1,1]])
    for step in (.04, .12):
        request = {'constraints': {'avoid_collision': True, 'velocity_scale': .4},
            'planning': {'linear_sampling': {'joint_step_rad': step}, 'collision_validation': {'resolution_rad': .05}}}
        result = planner.plan({'path_type': 'linear', 'joint_waypoints': [[0],[.24]]}, request, {})
        assert len(result['waypoints']) == (7 if step == .04 else 3)
    assert [r['resolution'] for r in requests] == [.05, .05]


def test_explicit_density_overrides_global_default():
    config = load_global_config()
    assert linear_sampling_settings() == (.03, .06)
    scene = apply_default_scene_settings({'move_defaults': {'planning': {'linear_sampling': {'joint_step_rad': .03}}}}, config)
    assert linear_sampling_settings(scene['move_defaults']) == (.03, .03)
    assert linear_sampling_settings({'strategy_params': {'cartesian_step': .01}})[0] == .01
