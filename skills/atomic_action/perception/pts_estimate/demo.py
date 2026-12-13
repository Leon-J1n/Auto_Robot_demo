"""Exercise both pose requests on the stationary commands.005 MuJoCo scene."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np

from execution.backends.mujoco.backend import MuJoCoExecutionBackend
from execution.resources import SceneResourceCoordinator
from skills.atomic_action.perception import get_frame, get_state, transform_pose
from .estimator import PointCloudPoseEstimator, PoseCandidate, PoseRequest


def inspect_input(request: PoseRequest) -> list[PoseCandidate]:
    """Replace with the collaborator's RGB-D predictor."""
    print(request.point_type, request.target, request.frame.rgb.shape, request.frame.depth.shape)
    return []


def main():
    root = Path(__file__).resolve().parents[4]
    path = root / "requests/commands.005/commands.005.json"
    task = json.loads(path.read_text(encoding="utf-8"))
    # The bundled OLS server imports sibling modules by their top-level names.
    ols = root / "services/object_library_server"
    sys.path.append(str(ols))
    resources = SceneResourceCoordinator(
        scene_file=path.parent / task["scene_file"],
        asset_root=ols / "data",
    ).resolve(task)
    backend = MuJoCoExecutionBackend()
    with TemporaryDirectory() as directory:
        try:
            backend.load(resources, Path(directory), camera_scene_json=resources.scene_file)
            backend.gripper_controller = backend.create_gripper_controller()
            state = get_state(backend, "arm1")
            print(state.arm, state.joint_names, state.joint_positions_rad)
            print("Gripper width (m):", state.gripper_width_m)
            wrist = get_frame(backend, "wrist")
            frame = get_frame(backend, "global")
            print(wrist.camera_id, wrist.depth.shape, frame.camera_id, frame.depth.shape)
            camera_from_tcp = transform_pose(state.world_from_tcp, source_frame="world",
                                             target_frame="camera", frame=frame)
            np.testing.assert_allclose(
                transform_pose(camera_from_tcp, source_frame="camera", target_frame="world", frame=frame),
                state.world_from_tcp, atol=1e-9,
            )
            estimator = PointCloudPoseEstimator(inspect_input)
            for operation, target in (("grasp", "Apple"), ("place", "Tray")):
                result = estimator.estimate_frame(
                    frame, state=state, point_type=operation, target=target,
                )
                print("Candidates:", result.candidates)
            assert backend.data.time == wrist.timestamp == frame.timestamp == state.timestamp
        finally:
            backend.close()


if __name__ == "__main__":
    main()
