"""In-process contract for pose inference. No model loading or motion execution."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Generic, Literal, Protocol, Sequence, TypeVar

import numpy as np
from scipy.spatial.transform import Rotation

from kinematics.core.geometry import transform
from sensors.camera import CameraFrame
from ..observation import ArmState, validate_frame

PointType = Literal["grasp", "place"]


@dataclass(frozen=True)
class PoseRequest:
    """Unmodified RGB-D observation and measured arm state for the algorithm."""

    point_type: PointType
    target: str | int
    instruction: str | None
    frame: CameraFrame
    state: ArmState


@dataclass(frozen=True)
class PoseCandidate:
    """World pose of the configured TCP, before closing or opening the gripper."""

    position_m: tuple[float, float, float]
    quaternion_xyzw: tuple[float, float, float, float]
    confidence: float
    gripper_width_m: float | None = None

    @property
    def world_from_tcp(self) -> np.ndarray:
        return transform(self.position_m, Rotation.from_quat(self.quaternion_xyzw).as_matrix())

    def __post_init__(self):
        for field, size in (("position_m", 3), ("quaternion_xyzw", 4)):
            values = np.asarray(getattr(self, field))
            if values.shape != (size,) or values.dtype.kind not in "fiu" or not np.isfinite(values).all():
                raise ValueError(f"{field} requires {size} finite numbers")
            object.__setattr__(self, field, tuple(map(float, values)))
        if not np.isclose(np.linalg.norm(self.quaternion_xyzw), 1., atol=1e-4, rtol=0):
            raise ValueError("quaternion_xyzw must be a unit quaternion")
        if not _finite_scalar(self.confidence) or not 0 <= self.confidence <= 1:
            raise ValueError("confidence must be in [0, 1]")
        object.__setattr__(self, "confidence", float(self.confidence))
        if self.gripper_width_m is not None:
            if not _finite_scalar(self.gripper_width_m) or self.gripper_width_m < 0:
                raise ValueError("gripper_width_m must be finite and nonnegative")
            object.__setattr__(self, "gripper_width_m", float(self.gripper_width_m))


def _finite_scalar(value) -> bool:
    return np.isscalar(value) and np.asarray(value).dtype.kind in "fiu" and np.isfinite(value)


class PosePredictor(Protocol):
    def __call__(self, request: PoseRequest) -> Sequence[PoseCandidate]:
        """Return an empty sequence if the model found no suitable pose."""
        ...


Cloud = TypeVar("Cloud")


class StagedPosePredictor(ABC, Generic[Cloud]):
    """Optional algorithm-side interface. The collaborator owns all three stages."""

    @abstractmethod
    def get_object_mask(self, request: PoseRequest) -> np.ndarray | None:
        """Return an HxW boolean mask in the original image, or None for the full frame."""

    @abstractmethod
    def get_point_cloud(self, request: PoseRequest, *, mask: np.ndarray | None) -> Cloud:
        """Build the model's own cloud from request.frame and the optional mask."""

    @abstractmethod
    def predict_poses(self, request: PoseRequest, cloud: Cloud) -> Sequence[PoseCandidate]:
        """Estimate world-frame TCP candidates for grasp or place."""

    def __call__(self, request: PoseRequest) -> Sequence[PoseCandidate]:
        mask = self.get_object_mask(request)
        if mask is not None and (not isinstance(mask, np.ndarray) or mask.dtype != np.bool_
                                 or mask.shape != request.frame.depth.shape):
            raise ValueError("Expected an HxW boolean mask matching the frame")
        cloud = self.get_point_cloud(request, mask=mask)
        return self.predict_poses(request, cloud)


@dataclass(frozen=True)
class PoseEstimate:
    point_type: PointType
    target: str | int
    arm: str
    camera_id: str
    sequence: int
    timestamp: float
    candidates: tuple[PoseCandidate, ...]
    frame: Literal["world"] = "world"


class PointCloudPoseEstimator:
    def __init__(self, predictor: PosePredictor):
        self.predictor = predictor

    def estimate_frame(
        self, frame: CameraFrame, *, state: ArmState, point_type: PointType,
        target: str | int, instruction: str | None = None,
    ) -> PoseEstimate:
        """Validate a single observation, invoke the predictor once and rank by confidence."""
        if point_type not in ("grasp", "place"):
            raise ValueError("point_type must be 'grasp' or 'place'")
        if not ((isinstance(target, str) and target.strip()) or (type(target) is int and target > 0)):
            raise ValueError("target must be a nonempty description or positive ID")
        if instruction is not None and not isinstance(instruction, str):
            raise ValueError("instruction must be a string")
        if frame.timestamp != state.timestamp:
            raise ValueError("Frame and arm state must have the same simulation time")
        validate_frame(frame)
        request = PoseRequest(point_type, target, instruction, frame, state)
        poses = tuple(self.predictor(request))
        if not all(isinstance(pose, PoseCandidate) for pose in poses):
            raise TypeError("Predictor must return PoseCandidate instances")
        ranked = tuple(sorted(poses, key=lambda pose: pose.confidence, reverse=True))
        return PoseEstimate(point_type, target, state.arm, frame.camera_id, frame.sequence,
                            frame.timestamp, ranked)
