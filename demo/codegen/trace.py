"""Collect applied controls separately from the high-level task and planner diagnostics."""
import json
import weakref

import mujoco
import numpy as np
from scipy.spatial.transform import Rotation


INITIAL = int(mujoco.mjtState.mjSTATE_INTEGRATION)
INPUT = int(mujoco.mjtState.mjSTATE_CTRL | mujoco.mjtState.mjSTATE_QFRC_APPLIED |
            mujoco.mjtState.mjSTATE_WARMSTART | mujoco.mjtState.mjSTATE_EQ_ACTIVE)


class ActionLog:
    """One arm's action boundaries. Preview backends may share this object by shallow copy."""

    def __init__(self, backend, trace=None, worker=None):
        self.owner = weakref.ref(backend)
        self.trace = trace
        self.worker = worker
        self.command_id = None
        self.events = worker.actions if worker is not None else trace.events

    def mark(self, backend, name, **args):
        if self.owner() is not backend:
            return
        step = len(self.worker.samples) if self.worker is not None else self.trace.count
        self.events.append(dict(step=step, arm=1, command_id=self.command_id, action=name, args=args))

    def motion(self, backend, trajectory):
        if self.owner() is not backend:
            return
        goal = np.asarray(trajectory["time_parameterized_waypoints"][-1])
        stroke = trajectory.get("stroke") or {}
        circular = "arc_center" in stroke and "arc_axis" in stroke
        if not circular and trajectory.get("path_type") != "linear":
            # Custom paths such as a changing pour angle need the full joint track.
            self.mark(backend, "move_joint", joints=goal.round(8).tolist())
            return
        model = backend.model
        state = mujoco.MjData(model)
        state.qpos[:] = backend.data.qpos
        state.qpos[backend.qpos_indices] = goal
        mujoco.mj_fwdPosition(model, state)
        base, tcp = backend.base_id, backend.tip_id
        rot = state.xmat[base].reshape(3, 3).T
        xyz = rot @ (state.site_xpos[tcp] - state.xpos[base])
        angles = Rotation.from_matrix(rot @ state.site_xmat[tcp].reshape(3, 3)).as_euler("xyz", degrees=True)
        pose = np.r_[xyz, angles].round(7).tolist()
        if circular:
            center = rot @ (np.asarray(stroke["arc_center"]) - state.xpos[base])
            axis = rot @ np.asarray(stroke["arc_axis"])
            self.mark(backend, "move_circular", pose=pose, arc_center=center.tolist(), arc_axis=axis.tolist())
        else:
            self.mark(backend, "move_linear", pose=pose)


class PhysicsTrace:
    """Record only solver inputs, never a per-frame stream of object positions."""

    def __init__(self, model):
        self.count = 0
        self.events = []
        self.initial = np.empty(mujoco.mj_stateSize(model, INITIAL))
        self.n = mujoco.mj_stateSize(model, INPUT)
        self.blocks = []
        self.masks = {}
        self.last_masks = None
        self.idle_qpos = self.idle_dofs = np.array([], dtype=int)

    def sample(self, model, data):
        if not self.count:
            mujoco.mj_getState(model, data, self.initial, INITIAL)
        # Some contact skills temporarily change the contact masks.
        masks = model.geom_contype.tobytes() + model.geom_conaffinity.tobytes()
        if masks != self.last_masks:
            self.masks[self.count] = np.frombuffer(masks, dtype=model.geom_contype.dtype)
            self.last_masks = masks
        offset = self.count % 1024
        if not offset:
            self.blocks.append(np.empty((1024, self.n + 2 * model.nu)))
        row = self.blocks[-1][offset]
        mujoco.mj_getState(model, data, row[:self.n], INPUT)
        row[self.n:] = model.actuator_forcerange.ravel()
        self.count += 1

    def merge(self, events, arm, start, length):
        for event in events:
            if start <= event["step"] < start + length:
                self.events.append(dict(event, arm=arm + 1, step=self.count + event["step"] - start))

    def save(self, path, model, data, metadata):
        if not self.count:
            mujoco.mj_getState(model, data, self.initial, INITIAL)
        self.events.sort(key=lambda e: e["step"])
        controls = np.vstack(self.blocks)[:self.count] if self.count else np.empty((0, self.n + 2*model.nu))
        np.savez_compressed(path, initial=self.initial, controls=controls,
                            mask_steps=list(self.masks), masks=list(self.masks.values()),
                            idle_qpos=self.idle_qpos, idle_dofs=self.idle_dofs,
                            final_qpos=data.qpos, meta=json.dumps(dict(metadata, events=self.events),
                                                                   allow_nan=False))
