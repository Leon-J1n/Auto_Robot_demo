import math

import numpy as np
import pytest

from atomic_action.motion.common.utils.validation import validate_move_request
from execution.runtime.convergence import GoalConvergence
from libraries.curobo.linear import validate_line


def move_limits(**constraints):
    request = validate_move_request({"target": {"type": "joint", "joint_positions": [0.]},
                                     "constraints": constraints})
    return request["constraints"]


@pytest.mark.parametrize("strategy,expected", [({}, 10.0), ({"max_joint_step": 10.0}, 10.0), ({"max_joint_step": .35}, .35)])
def test_move_request_carries_joint_continuity_limit(strategy, expected):
    request = validate_move_request({"target": {"type": "joint", "joint_positions": [0.]},
                                     "strategy_params": strategy})
    assert request["strategy_params"]["max_joint_step"] == expected


def test_move_defaults_and_explicit_limits():
    defaults = move_limits()
    assert defaults["position_tolerance"] == .01
    assert math.radians(defaults["orientation_tolerance"]) == pytest.approx(.05)
    assert move_limits(position_tolerance=.05, orientation_tolerance=10) == defaults
    tight = move_limits(position_tolerance=.003, orientation_tolerance=1)
    assert tight["position_tolerance"] == .003
    assert tight["orientation_tolerance"] == pytest.approx(1.)


@pytest.mark.parametrize("offset,angle,joint_error,expected", [
    (.01, .05, .001, True), (.01001, .05, .001, False),
    (.01, .0501, .001, False), (.00136, .00533, .002966, True),
])
def test_measured_endpoint(offset, angle, joint_error, expected):
    gate = GoalConvergence()
    sample = dict(reference_complete=True, contact_valid=True, holding_required=True,
                  position_error=offset, orientation_error=angle, joint_speed=0., joint_error=joint_error)
    gate.update(0., **sample)
    assert gate.update(.11, **sample)["converged"] is expected


@pytest.mark.parametrize("holding", [False, True])
@pytest.mark.parametrize("error,expected", [
    (.004999, True), (.005, False), (.005001, False),
])
def test_joint_limit_is_shared(holding, error, expected):
    gate = GoalConvergence()
    sample = dict(reference_complete=True, joint_error=error, joint_speed=0.,
                  position_error=0., orientation_error=0., holding_required=holding)
    gate.update(0., **sample)
    result = gate.update(.11, **sample)
    assert result["joint_tolerance_rad"] == .005
    assert result["converged"] is expected


def test_gpu_line_uses_motion_position_tolerance():
    targets = np.array([[0., 0., 0.], [.05, 0., 0.], [.1, 0., 0.]])
    orientations = np.tile([1., 0., 0., 0.], (3, 1))
    actual = targets.copy()
    actual[1, 1] = .01
    def validate():
        return validate_line(actual, orientations, (targets, orientations),
                             position_tolerance=.01, orientation_tolerance=.05)
    assert validate()["max_position_error_m"] == .01
    actual[1, 1] += .00001
    with pytest.raises(ValueError, match="Cartesian line"):
        validate()


def test_cpu_line_accepts_ten_mm_limit_and_rejects_excess():
    from planning.common.errors import PlanningError
    from planning.trajectory.time_parameterization import prepare_continuous_trajectory

    class PathGeometry:
        def __init__(self, deviation):
            self.deviation = deviation

        def forward(self, q):
            return {"position": [q[0], self.deviation * 4 * q[0] * (1 - q[0]), 0.]}

    request = {"motion": {"path_type": "linear"}, "planning": {"time_parameterization": {
        "max_velocity": [1.], "max_acceleration": [1.]}}}
    path = {"waypoints": [[0.], [1.]]}
    prepare_continuous_trajectory(path, request, kinematics=PathGeometry(.01))
    with pytest.raises(PlanningError, match="linear path tolerance"):
        prepare_continuous_trajectory(path, request, kinematics=PathGeometry(.011))
