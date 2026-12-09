from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from atomic_action.manipulation.grasp.action import GraspAction
from atomic_action.manipulation.release.action import ReleaseAction


@pytest.mark.parametrize("action", [GraspAction, ReleaseAction])
@pytest.mark.parametrize("limit,explicit,expected", [
    (.085, None, .085),
    (.12, None, .12),
    (.085, .06, .06),
])
def test_opening_uses_controller_limit_unless_requested(action, limit, explicit, expected):
    controller = Mock(maximum_width=limit)
    controller.close.return_value = {"contact_detected": False}
    runtime = SimpleNamespace(gripper_controller=controller)
    params = {} if explicit is None else {"open_width": explicit}
    action(robot_runtime=runtime).execute({"strategy_params": params})
    assert controller.open.call_args.args == (expected,)
