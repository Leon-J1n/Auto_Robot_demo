"""Re-simulate the recorded actuator inputs on the original MuJoCo clock."""
from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time

import mujoco
import numpy as np

from .trace import INITIAL, INPUT


def operation(event):
    key = "gripper_id" if event["action"] in ("grasp", "release") else "robot_id"
    return event["action"], {key: event["arm"], **event["args"]}


class Actions:
    def __init__(self, model, archive, events, viewer):
        self.model, self.data = model, mujoco.MjData(model)
        self.events, self.index = events, 0
        self.controls, self.step = archive["controls"], 0
        self.mask_changes = dict(zip(archive["mask_steps"], archive["masks"]))
        self.n = mujoco.mj_stateSize(model, INPUT)
        self.idle_dofs, self.idle_qpos = archive["idle_dofs"], archive["idle_qpos"]
        mujoco.mj_setState(model, self.data, archive["initial"], INITIAL)
        self.idle_pose = self.data.qpos[self.idle_qpos].copy()
        mujoco.mj_forward(model, self.data)
        self.viewer = viewer
        self.start = time.monotonic()

    def _advance(self, stop):
        m, d = self.model, self.data
        for k in range(self.step, stop):
            row = self.controls[k]
            with self.viewer.lock() if self.viewer else nullcontext():
                if k in self.mask_changes:
                    masks = self.mask_changes[k]
                    m.geom_contype[:] = masks[:m.ngeom]
                    m.geom_conaffinity[:] = masks[m.ngeom:]
                mujoco.mj_setState(m, d, row[:self.n], INPUT)
                m.actuator_forcerange[:] = row[self.n:].reshape(-1, 2)
                mujoco.mj_step(m, d)
                if self.idle_dofs.size:
                    d.qpos[self.idle_qpos] = self.idle_pose
                    d.qvel[self.idle_dofs] = 0.
            if self.viewer and k % max(1, round(1 / (60 * m.opt.timestep))) == 0:
                if not self.viewer.is_running():
                    raise RuntimeError("Viewer closed during simulation")
                self.viewer.sync()
                time.sleep(max(0., self.start + k * m.opt.timestep - time.monotonic()))
        self.step = stop

    def _next_step(self):
        return self.events[self.index]["step"] if self.index < len(self.events) else len(self.controls)

    def _execute(self, name, args):
        if self.index >= len(self.events) or operation(self.events[self.index]) != (name, args):
            raise ValueError(f"Action {self.index + 1} differs from paths.npz. Replan with skill_chain.py.")
        self.index += 1
        # Controls for overlapping actions share the same time axis, including simultaneous starts.
        self._advance(self._next_step())

    def move_joint(self, *, robot_id, joints):
        self._execute("move_joint", dict(robot_id=robot_id, joints=joints))

    def move_linear(self, *, robot_id, pose):
        self._execute("move_linear", dict(robot_id=robot_id, pose=pose))

    def move_circular(self, *, robot_id, pose, arc_center, arc_axis):
        self._execute("move_circular", dict(robot_id=robot_id, pose=pose, arc_center=arc_center, arc_axis=arc_axis))

    def grasp(self, *, gripper_id, grasp_force, open_width):
        self._execute("grasp", dict(gripper_id=gripper_id, grasp_force=grasp_force, open_width=open_width))

    def release(self, *, gripper_id, open_width):
        self._execute("release", dict(gripper_id=gripper_id, open_width=open_width))

    def run(self, program, expected):
        self._advance(self._next_step())
        program(self)
        if self.index != len(self.events):
            raise ValueError("Missing actions. Replan with skill_chain.py.")
        mujoco.mj_forward(self.model, self.data)
        error = float(np.max(np.abs(self.data.qpos - expected), initial=0.))
        if not np.isfinite(error) or error > 1e-5:
            raise RuntimeError(f"Final state diverged: max |Δqpos| = {error:.6g}")
        print(f"MuJoCo: {self.index} actions, {self.step} physics steps, max |Δqpos| = {error:.6g}")
        return self.data


def run_actions(script, program, *, viewer=False):
    folder = Path(script).resolve().parent
    with np.load(folder / "paths.npz", allow_pickle=False) as archive:
        meta = json.loads(str(archive["meta"]))
        xml = folder.parent / meta["model"]
        if meta["cameras"]:
            from sensors.camera_mujoco.scene import load_scene_with_cameras
            with TemporaryDirectory() as tmp:
                scene = Path(tmp) / "scene.json"
                scene.write_text(json.dumps(meta["scene"]), encoding="utf8")
                if meta["dual"]:
                    scene = folder.parent / "runtime/arm1/scene.json"
                model, _ = load_scene_with_cameras(xml, scene)
        else:
            model = mujoco.MjModel.from_xml_path(str(xml))
        sim = Actions(model, archive, meta["events"], None)
        if not viewer:
            return sim.run(program, archive["final_qpos"])
        from mujoco import viewer as mjviewer
        with mjviewer.launch_passive(model, sim.data, show_left_ui=False, show_right_ui=False) as view:
            sim.viewer = view
            sim.start = time.monotonic()
            result = sim.run(program, archive["final_qpos"])
            while view.is_running():
                view.sync()
                time.sleep(.04)
            return result
