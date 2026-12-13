"""Read one named RGB-D camera or arm without advancing the runtime."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass

import numpy as np

from sensors.camera import CameraFrame, CameraManager


@dataclass(frozen=True)
class ArmState:
    """Measured state of one arm, with world transforms in metres."""

    arm: str
    robot_object_id: int
    timestamp: float
    joint_names: tuple[str, ...]
    joint_positions_rad: np.ndarray
    world_from_base: np.ndarray
    world_from_tcp: np.ndarray
    gripper: dict | None

    def __post_init__(self):
        joints = self.joint_positions_rad
        if joints.ndim != 1 or not joints.size or not np.isfinite(joints).all():
            raise ValueError("Expected a finite joint vector")
        if len(self.joint_names) != len(joints):
            raise ValueError("Joint names and positions must have the same length")
        for transform in (self.world_from_base, self.world_from_tcp):
            require_transform(transform)

    @property
    def gripper_width_m(self) -> float | None:
        if self.gripper is None:
            return None
        return self.gripper.get("width")


def _is_rotation(r):
    return (r.shape == (3, 3) and np.isfinite(r).all()
            and np.allclose(r.T @ r, np.eye(3), atol=1e-6, rtol=0) and np.linalg.det(r) > 0)


def require_transform(value) -> np.ndarray:
    matrix = np.asarray(value, dtype=float)
    if (matrix.shape != (4, 4) or not np.isfinite(matrix).all()
            or not np.allclose(matrix[3], [0, 0, 0, 1], atol=1e-9, rtol=0)
            or not _is_rotation(matrix[:3, :3])):
        raise ValueError("Expected a finite rigid 4x4 transform")
    return matrix


def validate_frame(frame: CameraFrame) -> None:
    k = frame.intrinsics
    size = (k.height, k.width)
    if min(size) <= 0 or frame.rgb.shape != (*size, 3) or frame.rgb.dtype != np.uint8:
        raise ValueError("Expected HxWx3 uint8 RGB matching camera intrinsics")
    if frame.depth.shape != size or not np.issubdtype(frame.depth.dtype, np.floating):
        raise ValueError("Expected aligned HxW floating-point depth in metres")
    if min(k.fx, k.fy) <= 0 or not np.isfinite([k.fx, k.fy, k.cx, k.cy]).all():
        raise ValueError("Invalid pinhole intrinsics")
    pose = frame.camera_pose
    r = np.asarray(pose.rotation_matrix)
    if (np.shape(pose.position) != (3,) or not np.isfinite(pose.position).all()
            or not _is_rotation(r)):
        raise ValueError("Invalid camera pose")


def get_frame(runtime, camera_id: str) -> CameraFrame:
    """Capture exactly once. Camera aliases are resolved by the runtime."""
    if not isinstance(camera_id, str) or not camera_id.strip():
        raise ValueError("Expected a camera name")
    if isinstance(runtime, CameraManager):
        frame = runtime.get_current_frame(camera_id)
    else:
        frame = runtime.get_camera_frame(camera_id)
    validate_frame(frame)
    return frame


def get_state(runtime, arm: str) -> ArmState:
    """Read a single-arm MuJoCo backend or select one from a scene-arm map."""
    if not isinstance(arm, str) or not arm.strip():
        raise ValueError("An arm name is required")
    if isinstance(runtime, Mapping):
        # Each dual-arm worker runs a single-arm subscene named arm1.
        backend = runtime[arm]
    else:
        if arm != "arm1":
            raise KeyError(f"Single-arm runtime has no {arm!r}")
        backend = runtime
    state = backend.get_state()
    tcp = backend.get_end_effector_pose()
    transform = np.eye(4)
    transform[:3, :3] = tcp["rotation_matrix"]
    transform[:3, 3] = tcp["position"]
    return ArmState(
        arm=arm, robot_object_id=state["robot_object_id"], joint_names=tuple(state["joint_names"]),
        joint_positions_rad=np.array(state["joints"], dtype=float),
        world_from_base=np.array(state["base_transform"], dtype=float),
        world_from_tcp=transform, gripper=deepcopy(state.get("gripper")),
        timestamp=state["simulation_time"],
    )


class GetFrameAction:
    def __init__(self, config=None, *, robot_runtime=None):
        self.robot_runtime = robot_runtime

    def execute(self, request):
        return get_frame(self.robot_runtime, request["camera_id"])


class GetStateAction:
    def __init__(self, config=None, *, robot_runtime=None):
        self.robot_runtime = robot_runtime

    def execute(self, request):
        return get_state(self.robot_runtime, request["arm"])
