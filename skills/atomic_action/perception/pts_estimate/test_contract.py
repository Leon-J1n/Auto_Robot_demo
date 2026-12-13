"""Offline contract examples. No simulator, device, model weights or service required."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from kinematics import IKError, IKResult
from sensors.camera import CameraFrame, CameraIntrinsics, CameraManager, CameraPose
from skills.atomic_action.perception import (
    GetFrameAction, GetStateAction, get_frame, get_state, transform_pose, validate_pose,
)
from skills.atomic_action.perception.pts_estimate import (
    PointCloudPoseEstimator, PoseCandidate, PoseRequest, StagedPosePredictor,
)


@pytest.fixture
def frame():
    return CameraFrame(
        "wrist_camera", 1.5, 7, np.arange(27, dtype=np.uint8).reshape(3, 3, 3),
        np.array([[np.nan, 0, -1], [np.inf, 2, 2], [2, 2, 2]]),
        CameraIntrinsics(3, 3, 2., 4., 1., 1.),
        CameraPose(np.array([1., 2., 3.]), np.eye(3), np.array([1., 0., 0., 0.])),
    )


@pytest.fixture
def backend(frame):
    return SimpleNamespace(
        get_camera_frame=Mock(return_value=frame),
        get_state=Mock(return_value=dict(
            robot_object_id=8, joint_names=["j2", "j1"], joints=[.2, .1],
            base_transform=np.eye(4), gripper={"width": .04}, simulation_time=1.5,
        )),
        get_end_effector_pose=Mock(return_value=dict(position=[1., 2., 3.], rotation_matrix=np.eye(3))),
    )


def test_select_camera_and_arm(backend, frame):
    assert GetFrameAction(robot_runtime=backend).execute({"camera_id": "wrist"}) is frame
    backend.get_camera_frame.assert_called_once_with("wrist")
    manager = CameraManager({"wrist": SimpleNamespace(get_current_frame=lambda: frame)})
    assert get_frame(manager, "wrist") is frame
    with pytest.raises(KeyError):
        get_frame(manager, "global")
    with pytest.raises(KeyError):
        get_state(backend, "arm2")
    arms = {"arm1": None, "arm2": backend}
    state = GetStateAction(robot_runtime=arms).execute({"arm": "arm2"})
    assert state.arm == "arm2" and state.robot_object_id == 8
    assert state.joint_names == ("j2", "j1")
    backend.get_state.return_value["joints"][0] = 4.
    backend.get_state.return_value["gripper"]["width"] = 0.
    np.testing.assert_allclose(state.joint_positions_rad, [.2, .1])
    np.testing.assert_allclose(state.world_from_tcp[:3, 3], [1, 2, 3])
    assert state.gripper_width_m == .04


def test_transform_all_frames(backend, frame):
    state = get_state(backend, "arm1")
    base = np.eye(4)
    base[:3, 3] = [1., 0., 0.]
    state = replace(state, world_from_base=base)
    pose = CameraPose(np.array([1., 2., 3.]),
                      np.array([[0., 0., 1.], [0., 1., 0.], [-1., 0., 0.]]),
                      np.array([1., 0., 1., 0.]) / np.sqrt(2))
    ctx = dict(frame=replace(frame, camera_pose=pose), state=state)
    local = np.eye(4)
    local[2, 3] = -2
    relative = transform_pose(local, source_frame="camera", target_frame="base", **ctx)
    np.testing.assert_allclose(relative[:3, 3], [-2., 2., 3.])
    np.testing.assert_allclose(relative[:3, :3], pose.rotation_matrix)
    world = transform_pose(relative, source_frame="base", target_frame="world", **ctx)
    tcp = transform_pose(world, source_frame="world", target_frame="tcp", **ctx)
    np.testing.assert_allclose(tcp[:3, 3], [-2., 0., 0.])
    np.testing.assert_allclose(transform_pose(tcp, source_frame="tcp", target_frame="camera", **ctx), local)


def test_invalid_transforms(backend, frame):
    with pytest.raises(ValueError, match="CameraFrame"):
        transform_pose(np.eye(4), source_frame="camera", target_frame="world")
    with pytest.raises(ValueError, match="simulation time"):
        transform_pose(np.eye(4), source_frame="camera", target_frame="tcp",
                       frame=replace(frame, timestamp=2.), state=get_state(backend, "arm1"))
    with pytest.raises(ValueError, match="rigid"):
        transform_pose(np.diag([-1., 1., 1., 1.]), source_frame="world", target_frame="world")


def test_validate_endpoint_branches(backend):
    state = get_state(backend, "arm1")
    kin, checker = Mock(), Mock()
    kin.solve_all.return_value = IKResult(solutions=[np.array([0., 0.]), np.array([.3, .4])])
    checker.check.side_effect = [SimpleNamespace(in_collision=True), SimpleNamespace(in_collision=False)]
    candidate = PoseCandidate((1., 2., 3.), (0., 0., 1., 0.), .8, .05)
    check = validate_pose(candidate.world_from_tcp, state=state, kinematics=kin,
                          checker=checker, safety_distance_m=.004, gripper_width_m=.05)
    assert check.valid and check.checked_solutions == 2
    np.testing.assert_allclose(check.joint_positions_rad, [.3, .4])
    np.testing.assert_allclose(kin.solve_all.call_args.kwargs["seed"], state.joint_positions_rad)
    np.testing.assert_allclose(kin.solve_all.call_args.args[0]["rotation_matrix"], np.diag([-1, -1, 1]))
    assert checker.check.call_args.kwargs == {"safety_distance": .004, "gripper_width": .05}


def test_validation_failures(backend):
    kin, checker = Mock(), Mock()
    args = dict(state=get_state(backend, "arm1"), kinematics=kin, checker=checker)
    with pytest.raises(ValueError, match="rigid"):
        validate_pose(np.zeros((4, 4)), **args)
    with pytest.raises(ValueError, match="safety_distance"):
        validate_pose(np.eye(4), **args, safety_distance_m=-.1)
    kin.solve_all.assert_not_called()
    kin.solve_all.side_effect = IKError("no solution")
    result = validate_pose(np.eye(4), **args)
    assert result.status == "ik_failed" and not result.valid
    checker.check.assert_not_called()
    kin.solve_all.side_effect = None
    kin.solve_all.return_value = IKResult(solutions=[np.array([.2, .1])])
    checker.check.return_value.in_collision = True
    result = validate_pose(np.eye(4), **args)
    assert result.status == "goal_collision" and result.joint_positions_rad is None
    checker.check.side_effect = RuntimeError("checker unavailable")
    with pytest.raises(RuntimeError, match="unavailable"):
        validate_pose(np.eye(4), **args)


def test_locate_saves_the_acquired_frame(backend, tmp_path):
    from skills.atomic_action.perception.location.strategies import UnknownObjectLocate

    request = {"strategy_params": {"camera_id": "wrist", "save_dir": tmp_path}}
    result = UnknownObjectLocate().locate(request, {"runtime": backend})
    backend.get_camera_frame.assert_called_once_with("wrist")
    observation = result["observation"]
    np.testing.assert_array_equal(np.load(observation["saved_files"]["depth_m"]), observation["depth"])


@pytest.mark.parametrize("operation", ["grasp", "place"])
def test_model_contract(backend, operation):
    frame = get_frame(backend, "wrist")
    state = get_state(backend, "arm1")

    def predict(request: PoseRequest):
        assert request.point_type == operation and request.target == 3
        assert request.frame is frame and request.state is state
        assert request.frame.rgb is frame.rgb and request.frame.depth is frame.depth
        assert not hasattr(request, "cloud")
        return [
            PoseCandidate((1., 2., 3.), (0., 0., 0., 1.), .4),
            PoseCandidate((1., 2., 4.), (0., 0., 0., 1.), .8, .04),
        ]

    result = PointCloudPoseEstimator(predict).estimate_frame(
        frame, state=state, point_type=operation, target=3)
    assert result.frame == "world" and result.sequence == 7
    assert result.camera_id == "wrist_camera" and result.arm == "arm1"
    assert [p.confidence for p in result.candidates] == [.8, .4]
    backend.get_camera_frame.assert_called_once()


def test_staged_predictor_owns_mask_and_cloud(backend, frame):
    supplied_mask = np.ones(frame.depth.shape, dtype=bool)
    supplied_cloud = object()

    class FakePredictor(StagedPosePredictor[object]):
        def get_object_mask(self, request):
            assert request.frame is frame
            return supplied_mask

        def get_point_cloud(self, request, *, mask):
            assert request.frame is frame and mask is supplied_mask
            return supplied_cloud

        def predict_poses(self, request, cloud):
            assert cloud is supplied_cloud
            return []

    estimator = PointCloudPoseEstimator(FakePredictor())
    args = dict(state=get_state(backend, "arm1"), point_type="grasp", target="apple")
    assert estimator.estimate_frame(frame, **args).candidates == ()
    supplied_mask = supplied_mask[:2]
    with pytest.raises(ValueError, match="mask"):
        estimator.estimate_frame(frame, **args)


def test_invalid_observation_never_reaches_predictor(backend, frame):
    predict = Mock(return_value=[])
    estimator = PointCloudPoseEstimator(predict)
    args = dict(state=get_state(backend, "arm1"), point_type="place", target="tray")
    with pytest.raises(ValueError, match="same simulation time"):
        estimator.estimate_frame(replace(frame, timestamp=2.), **args)
    with pytest.raises(ValueError, match="depth"):
        estimator.estimate_frame(replace(frame, depth=frame.depth[:2]), **args)
    with pytest.raises(ValueError, match="point_type"):
        estimator.estimate_frame(frame, **dict(args, point_type="pick"))
    predict.assert_not_called()
    assert estimator.estimate_frame(frame, **args).candidates == ()
    predict.return_value = [{"pose": None}]
    with pytest.raises(TypeError, match="PoseCandidate"):
        estimator.estimate_frame(frame, **args)


@pytest.mark.parametrize("invalid", [
    dict(position_m=[0, np.nan, 0]), dict(quaternion_xyzw=[0, 0, 0, 2]),
    dict(confidence=1.01), dict(confidence=True), dict(gripper_width_m=-.1),
])
def test_reject_invalid_pose(invalid):
    args = dict(position_m=(1, 2, 3), quaternion_xyzw=(0, 0, 0, 1), confidence=.9)
    with pytest.raises(ValueError):
        PoseCandidate(**{**args, **invalid})
