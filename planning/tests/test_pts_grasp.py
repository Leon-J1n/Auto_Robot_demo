"""Check the commands adapter independently of OLS, model weights and the simulator."""
from pathlib import Path
import json
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from demo.interaction.object_library import GraspResolutionError
from demo.interaction.pts_grasp import PointCloudGraspResolver
from demo.output_layout import summary_view
from sensors.camera import CameraFrame, CameraIntrinsics, CameraPose
from skills.atomic_action.perception.pts_estimate import PoseCandidate
from skills.task_skill import expand_tasks


@pytest.fixture
def setup(monkeypatch):
    path = Path(__file__).resolve().parents[2] / "requests/commands.005/commands.005.json"
    task = json.loads(path.read_text(encoding="utf-8"))
    scene = json.loads((path.parent / task["scene_file"]).read_text(encoding="utf-8"))
    commands, *_ = expand_tasks(task["commands"])
    resources = SimpleNamespace(scene=scene)
    calibration = np.eye(4)
    calibration[2, 3] = .12
    monkeypatch.setattr("demo.interaction.pts_grasp.control_from_grasp_frame", lambda _: calibration)
    frame = CameraFrame(
        "global_camera", 1., 0, np.zeros((4, 5, 3), np.uint8), np.ones((4, 5)),
        CameraIntrinsics(5, 4, 1., 1., 2., 1.5), CameraPose(np.zeros(3), np.eye(3), np.array([1., 0., 0., 0.])),
    )
    backend = SimpleNamespace(
        get_camera_frame=Mock(return_value=frame),
        get_state=lambda: dict(robot_object_id=2, joint_names=["j1"], joints=[.1],
                               base_transform=np.eye(4), simulation_time=1.),
        get_end_effector_pose=lambda: dict(position=[0., 0., 0.], rotation_matrix=np.eye(3)),
    )
    predictor = Mock(return_value=[
        PoseCandidate((1., 2., 3.), (0., 0., 0., 1.), .8),
        PoseCandidate((2., 2., 3.), (0., 0., 0., 1.), .7),
    ])
    resolver = PointCloudGraspResolver(None, Mock(revision=0), backend,
                                       commands=commands, predictor=predictor)
    return resolver, resources, predictor


def test_pts_commands_share_only_one_interaction(setup):
    resolver, resources, predictor = setup
    resolver.set_command_context("1.approach")
    pick = resolver.resolve(7, resources, {})
    selected = pick["candidates"][1]
    assert selected["pose_source"] == "pts_estimate"
    assert selected["world_from_control"][2][3] == 3.
    assert selected["world_from_grasp"][2][3] == pytest.approx(3.12)
    resolver.remember_selection(dict(pick, selected=selected))
    resolver.set_command_context("1.pick")
    assert resolver.resolve(7, resources, {})["candidates"] == [selected]
    for command, target in (("1.place.put", 13), ("2.pick", 8), ("2.place.put", 13)):
        resolver.set_command_context(command)
        resolver.resolve(target, resources, {}, preflight=target == 13)
    calls = [call.args[0] for call in predictor.call_args_list]
    assert [(req.point_type, req.target) for req in calls] == [
        ("grasp", 7), ("place", 13), ("grasp", 8), ("place", 13)]
    assert "Apple" in calls[1].instruction and "Banana" in calls[3].instruction
    assert calls[0].frame is resolver.backend.get_camera_frame.return_value
    assert resolver.backend.get_camera_frame.call_count == 4
    summary = summary_view(dict(pts_estimates=resolver.estimates, pose_estimator="pts_estimate"))
    assert [row["operation_id"] for row in summary["pts_estimates"]] == [
        "1.pick", "1.place.put", "2.pick", "2.place.put"]


@pytest.mark.parametrize("error", [None, ValueError("model failure")])
def test_pts_failure_does_not_fall_back(setup, error):
    resolver, resources, predictor = setup
    predictor.return_value = []
    predictor.side_effect = error
    resolver.set_command_context("1.place.put")
    with pytest.raises(GraspResolutionError, match="1.place.put") as failure:
        resolver.resolve(13, resources, {})
    assert failure.value.details["error_code"] == "PTS_ESTIMATE_FAILED"
    assert resolver.estimates[0]["error"]
    predictor.assert_called_once()
