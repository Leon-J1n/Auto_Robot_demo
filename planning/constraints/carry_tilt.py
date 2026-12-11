"""Soft preference for preserving the gripper axis while carrying a payload."""
import mujoco
import numpy as np


class CarryTilt:
    def __init__(self, runtime, start):
        self.model = runtime.model
        self.data = mujoco.MjData(self.model)
        self.data.qpos[:] = runtime.data.qpos
        self.indices = runtime.qpos_indices
        self.site = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_SITE, "grasp_center")
        if self.site < 0:
            self.site = getattr(runtime, "end_effector_site_id", None)
            if self.site is None:
                self.site = runtime.tip_id
        self.reference = self.axis(start).copy()

    @classmethod
    def for_motion(cls, runtime, start):
        controller = getattr(runtime, "gripper_controller", None)
        if controller is None or not controller.get_state().get("holding"):
            return None
        return cls(runtime, start)

    def axis(self, joints):
        self.data.qpos[self.indices] = joints
        mujoco.mj_kinematics(self.model, self.data)
        return self.data.site_xmat[self.site].reshape(3, 3)[:, 2]

    def score(self, path):
        points = np.asarray(path)
        distances = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
        samples = np.linspace(0., distances[-1], max(2, int(np.ceil(distances[-1] / .08)) + 1))
        joints = np.column_stack([np.interp(samples, distances, column) for column in points.T])
        peak = max(np.arccos(np.clip(self.reference @ self.axis(q), -1., 1.)) for q in joints)
        # Allow small tilts freely. Larger excursions compete with joint travel.
        return float(4. * max(0., peak - np.deg2rad(30.))), float(np.rad2deg(peak))

    def approach_limit(self, goal):
        # Permit a requested change of attitude, but avoid gratuitous overturning.
        final = np.rad2deg(np.arccos(np.clip(self.reference @ self.axis(goal), -1., 1.)))
        return max(60., final + 15.)

    def check_approach(self, path):
        from planning.common.errors import PlanningError
        cost, peak = self.score(path)
        limit = self.approach_limit(path[-1])
        if peak > limit:
            raise PlanningError('持物接近路径的夹爪倾角超过允许范围',
                                code='PATH_CONSTRAINT_INFEASIBLE', recoverable=True,
                                details={'peak_deg': peak, 'limit_deg': limit})
        return cost, peak
