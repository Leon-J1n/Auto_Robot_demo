"""Coordinate changes and endpoint checks for simulation TCP poses."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np

from kinematics import IKError, KinematicsService
from kinematics.core.geometry import transform
from sensors.camera import CameraFrame
from .observation import ArmState, require_transform

FrameName = Literal["world", "base", "tcp", "camera"]


def transform_pose(
    pose: np.ndarray, *, source_frame: FrameName, target_frame: FrameName,
    state: ArmState | None = None, frame: CameraFrame | None = None,
) -> np.ndarray:
    """Convert source_from_pose to target_from_pose using one simulation snapshot."""
    if state is not None and frame is not None and state.timestamp != frame.timestamp:
        raise ValueError("Frame and arm state must have the same simulation time")

    def world_from(name):
        if name == "world":
            return np.eye(4)
        if name == "camera":
            if frame is None:
                raise ValueError("camera requires a CameraFrame")
            camera = frame.camera_pose
            return require_transform(transform(camera.position, camera.rotation_matrix))
        if name in ("base", "tcp"):
            if state is None:
                raise ValueError(f"{name} requires an ArmState")
            return state.world_from_base if name == "base" else state.world_from_tcp
        raise ValueError(f"Unknown coordinate frame: {name!r}")

    world_pose = world_from(source_frame) @ require_transform(pose)
    return np.linalg.solve(world_from(target_frame), world_pose)


@dataclass(frozen=True)
class PoseValidation:
    status: Literal["valid", "ik_failed", "goal_collision"]
    checked_solutions: int
    joint_positions_rad: np.ndarray | None = None
    message: str = ""

    @property
    def valid(self) -> bool:
        return self.status == "valid"


def validate_pose(
    world_from_tcp: np.ndarray, *, state: ArmState, kinematics: KinematicsService,
    checker, safety_distance_m: float = .003, gripper_width_m: float | None = None,
) -> PoseValidation:
    """Check IK and goal collisions in the caller's synchronized planning scene.

    The IK service verifies joint limits and FK residuals. No path is planned.
    """
    pose = require_transform(world_from_tcp)
    if not np.isfinite(safety_distance_m) or safety_distance_m < 0:
        raise ValueError("safety_distance_m must be finite and nonnegative")
    options = {"safety_distance": safety_distance_m}
    if gripper_width_m is not None:
        if not np.isfinite(gripper_width_m) or gripper_width_m < 0:
            raise ValueError("gripper_width_m must be finite and nonnegative")
        options["gripper_width"] = gripper_width_m
    target = {"position": pose[:3, 3], "rotation_matrix": pose[:3, :3]}
    try:
        result = kinematics.solve_all(target, seed=state.joint_positions_rad)
    except IKError as exc:
        return PoseValidation("ik_failed", 0, message=str(exc))
    if not result.solutions:
        return PoseValidation("ik_failed", 0, message="No IK solutions returned")
    for index, joints in enumerate(result.solutions, 1):
        if not checker.check(joints, **options).in_collision:
            return PoseValidation("valid", index, np.array(joints, dtype=float))
    return PoseValidation("goal_collision", len(result.solutions))
