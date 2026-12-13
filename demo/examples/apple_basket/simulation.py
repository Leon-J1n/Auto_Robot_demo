"""MuJoCo adapter for the UR5 apple/basket example. Never sends robot commands."""
from contextlib import contextmanager
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import mujoco
import numpy as np
from scipy.spatial.transform import Rotation

from demo.run_demo import ROOT, _scene_coordinator
from demo.interaction.object_library import apply_ols_friction
from execution.backends.mujoco.backend import MuJoCoExecutionBackend
from services.object_library import LocalObjectLibraryService, ObjectLibraryClient
from skills.atomic_action.manipulation.grasp.action import GraspAction
from skills.atomic_action.manipulation.release.action import ReleaseAction


SCENE = ROOT / "requests/commands.005/ur5_table_sorting.json"
HERE = Path(__file__).parent


def task(commands):
    return dict(schema_version="2.0", request_id="apple-in-basket",
                scene_id=3, scene_version=4, scene_file=str(SCENE), commands=commands)


def check_placement(objects):
    apple = np.array(objects["Apple"]["position"])
    basket = np.array(objects["Basket"]["position"])
    delta = apple - basket
    print("苹果相对篮子中心的偏移 (m)", delta.round(5))
    if not (np.linalg.norm(delta[:2]) < .10 and .015 < delta[2] < .12):
        raise RuntimeError("苹果未落入篮子中心附近的预期区域")


def base_pose(backend, joints):
    model = backend.model
    state = mujoco.MjData(model)
    state.qpos[:] = backend.data.qpos
    state.qpos[backend.qpos_indices] = joints
    mujoco.mj_forward(model, state)
    base, tcp = backend.base_id, backend.tip_id
    rot = state.xmat[base].reshape(3, 3).T
    xyz = rot @ (state.site_xpos[tcp] - state.xpos[base])
    angles = Rotation.from_matrix(rot @ state.site_xmat[tcp].reshape(3, 3)).as_euler("xyz", degrees=True)
    return np.r_[xyz, angles]


@contextmanager
def simulation(viewer=False):
    with TemporaryDirectory() as tmp:
        resources = _scene_coordinator(SCENE, None).resolve(task([]))
        with LocalObjectLibraryService() as service:
            apply_ols_friction(resources, ObjectLibraryClient(service.url))
        backend = MuJoCoExecutionBackend()
        try:
            backend.load(resources, Path(tmp), camera_scene_json=SCENE)
            backend.gripper_controller = backend.create_gripper_controller()
            if viewer:
                backend.open_viewer()
            backend.advance_gripper(1.)
            yield backend
            if viewer:
                backend.wait_for_viewer_close()
        finally:
            backend.close()


class Actions:
    """Bind each visible primitive to its saved, time-parameterized joint path."""

    def __init__(self, backend, paths):
        self.backend = backend
        self.paths = paths
        self.index = 0

    def _move(self, robot_id, kind, goal):
        key = f"{self.index}_{kind}"
        q = self.paths[key]
        expected = q[-1] if kind == "joint" else base_pose(self.backend, q[-1])
        if robot_id != 1 or not np.allclose(expected, goal, atol=1e-5, rtol=0):
            raise ValueError(f"{key} 目标与轨迹不一致，请重新规划")
        result = self.backend.execute_trajectory(dict(
            time_parameterized_waypoints=q, timestamps=self.paths[key + "_t"],
            goal_tolerances=dict(position_tolerance=.01, orientation_tolerance=.05)))
        if result.get("grasp_error") or not result["motion_completed"]:
            raise RuntimeError(result.get("grasp_error") or "运动未完成")
        self.index += 1

    def move_joint(self, robot_id, joints):
        self._move(robot_id, "joint", joints)

    def move_linear(self, robot_id, pose):
        self._move(robot_id, "linear", pose)

    def grasp(self, gripper_id, grasp_force, open_width):
        if gripper_id != 1:
            raise ValueError("unknown gripper")
        result = GraspAction(robot_runtime=self.backend).execute(dict(strategy_params=dict(
            grasp_force=grasp_force, close_width=open_width, hold_force=float(self.paths["hold_force"]))))
        if not result["success"] or self.backend.gripper_controller.held_name != "Apple":
            raise RuntimeError(result.get("error") or "未抓住苹果")

    def release(self, gripper_id, open_width):
        if gripper_id != 1:
            raise ValueError("unknown gripper")
        ReleaseAction(robot_runtime=self.backend).execute(dict(strategy_params=dict(open_width=open_width)))
        self.backend.advance_gripper(.25)


def run_actions(program):
    with np.load(HERE / "paths.npz", allow_pickle=False) as paths, simulation("--viewer" in sys.argv) as sim:
        program(Actions(sim, paths))
        check_placement(sim.get_state()["objects"])
