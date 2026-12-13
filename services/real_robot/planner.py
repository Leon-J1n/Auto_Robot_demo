"""Offline single-arm Piper plan generation. No controller or simulator calls."""
from pathlib import Path
import re

import numpy as np
from scipy.spatial.transform import Rotation

from kinematics import IKError, KinematicsService
from libraries.kinematic_chain.model import rigid_transform
from libraries.kinematic_chain.urdf import UrdfRobotModel
from .developer_protocol import validate_event, validate_output
from .perception import inspect_frames, tcp_matrix
from .protocol import validate_plan


def validate_brain(brain):
    if not isinstance(brain, dict) or set(brain) != {"task_key", "observation_revision", "task", "targets"}:
        raise ValueError("expected task_key, observation_revision, task and targets")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}/[0-9a-f]{32}", brain["task_key"]):
        raise ValueError("invalid task_key")
    rev = brain["observation_revision"]
    if type(rev) is not int or rev < 1:
        raise ValueError("invalid observation_revision")
    task = brain["task"]
    if task.get("schema_version") != "2.0" or not isinstance(task.get("request_id"), str) or not task["request_id"]:
        raise ValueError("task requires schema_version 2.0 and request_id")
    commands = task["commands"]
    if not isinstance(commands, list) or not 1 <= len(commands) <= 100:
        raise ValueError("expected 1-100 commands")
    seen = set()
    for cmd in commands:
        cid = cmd["command_id"]
        deps = cmd.get("depends_on", [])
        if not isinstance(cid, str) or not cid or cid in seen:
            raise ValueError("command_id must be unique and nonempty")
        if cmd["arm"] != "arm1" or not isinstance(deps, list) or not set(deps) <= seen:
            raise ValueError("expected arm1 and dependencies in execution order")
        if not isinstance(cmd["parameters"], dict) or not isinstance(cmd["skill_name"], str):
            raise ValueError("invalid command")
        seen.add(cid)
    ids = set()
    if not isinstance(brain["targets"], list):
        raise ValueError("targets must be an array")
    for target in brain["targets"]:
        tid = target["target_id"]
        if type(tid) is not int or tid < 1 or tid in ids or type(target["camera_id"]) is not int:
            raise ValueError("expected unique positive target_id and integer camera_id")
        ids.add(tid)


def positive(value, name):
    if type(value) not in (int, float) or not 0 < value < np.inf:
        raise ValueError(f"{name} must be positive")
    return value


class Piper:
    def __init__(self, config, obs, report):
        if config["robot"]["count"] != 1 or config["robot"]["items"][0]["dof"] != 6:
            raise ValueError("only single-arm Piper is supported")
        self.gripper = config["gripper"]["items"][0]
        self.tool = rigid_transform(self.gripper["tcp_to_flange"], "flange_from_tcp")
        state = obs["robot"]["items"][0]
        self.q = np.array(state["joint_positions_rad"], dtype=float)
        self.tcp = tcp_matrix(state)
        model = UrdfRobotModel(Path(__file__).with_name("piper.urdf"), base_link="base_link",
                               tip_link="link6", tcp_transform=self.tool, initial_joints=self.q)
        limits = np.asarray(config["robot"]["items"][0]["joint_limits_rad"])
        model.limits[:, 0] = np.maximum(model.limits[:, 0], limits[:, 0])
        model.limits[:, 1] = np.minimum(model.limits[:, 1], limits[:, 1])
        if np.any(self.q < model.limits[:, 0]) or np.any(self.q > model.limits[:, 1]):
            raise ValueError("joint state outside device/URDF limits")
        self.kin = KinematicsService(model)
        self.kin.ik_validation = dict(self.kin.ik_validation, position_tolerance_m=.0005,
                                      orientation_tolerance_rad=.005)
        pose = self.kin.forward(self.q)
        distance = float(np.linalg.norm(pose["position"] - self.tcp[:3, 3]))
        angle = float(Rotation.from_matrix(pose["rotation_matrix"].T @ self.tcp[:3, :3]).magnitude())
        report.update(fk_error_m=distance, fk_error_rad=angle, joint_limits_rad=model.limits.tolist(),
                      tcp_is_flange=bool(np.allclose(self.tool, np.eye(4))))
        if distance > .005 or angle > .035:
            raise ValueError("joint FK and observed TCP disagree")
        self.steps = []
        self.samples = 0

    def solve(self, pos, rot, continuous):
        self.q = self.kin.solve_one(
            dict(position=pos, rotation_matrix=rot), seed=self.q, backend="jacobian",
            policy="continuous" if continuous else "nearest",
            max_joint_step=.35 if continuous else None).solution
        self.samples += 1

    def linear(self, end):
        start, rot = self.tcp[:3, 3], self.tcp[:3, :3]
        distance = np.linalg.norm(end - start)
        if not 0 < distance <= 1.5:
            raise ValueError("invalid linear distance")
        count = int(np.ceil(distance / .005))
        for point in np.linspace(start, end, count + 1)[1:]:
            self.solve(point, rot, True)
        angles = Rotation.from_matrix(rot).as_euler("xyz", degrees=True)
        self.steps.append(dict(atomic_action="move_linear",
                               args=dict(robot_id=1, pose=np.r_[end, angles].tolist(), speed_scale=.03)))
        self.tcp[:3, 3] = end

    def pickup(self, params, locations, profile):
        tid = params["target"]
        if type(tid) is not int or tid not in locations:
            raise ValueError("missing PickUp target")
        location = locations[tid]
        if not profile or np.allclose(self.tool, np.eye(4)):
            raise ValueError("PickUp needs a calibrated grasp TCP and local grasp profile")
        if not location["masked"] or location["camera_id"] != profile["camera_id"]:
            raise ValueError("PickUp requires a mask from the configured camera")
        force = positive(params.get("grasp_force", 1.), "grasp_force")
        if force > 3:
            raise ValueError("Piper grasp_force exceeds 3")
        pos = np.array(location["surface_base_m"])
        pos[2] -= positive(profile["surface_to_center_m"], "surface_to_center_m")
        pre = pos + [0, 0, positive(profile["approach_m"], "approach_m")]
        quat = np.asarray(profile["tcp_quaternion_xyzw"], dtype=float)
        if quat.shape != (4,) or not np.isclose(np.linalg.norm(quat), 1., atol=.001):
            raise ValueError("profile needs a unit TCP quaternion")
        rot = Rotation.from_quat(quat).as_matrix()
        self.solve(pre, rot, False)
        self.steps.extend([
            dict(atomic_action="release", args=dict(gripper_id=1, open_width=self.gripper["max_width_m"])),
            dict(atomic_action="move_joint", args=dict(robot_id=1, joints=self.q.tolist(), speed_scale=.03))])
        self.tcp[:3, :3], self.tcp[:3, 3] = rot, pre
        self.linear(pos)
        self.steps.append(dict(atomic_action="grasp", args=dict(gripper_id=1, open_width=0., grasp_force=force)))
        self.linear(pos + [0, 0, positive(params.get("distance", .05), "distance")])

    def compile(self, commands, locations, profile):
        for cmd in commands:
            skill, args = cmd["skill_name"], cmd["parameters"]
            if skill == "observe" and not args and cmd is commands[-1]:
                self.steps.append(dict(atomic_action="observe", args={}))
            elif skill in ("lift_up", "put_down", "shift_down") and set(args) <= {"distance"}:
                sign = 1 if skill == "lift_up" else -1
                self.linear(self.tcp[:3, 3] + [0, 0, sign * positive(args.get("distance", .02), "distance")])
            elif skill == "move_to" and set(args) <= {"target", "distance_m", "relation", "planning_method"}:
                if args["target"] != "end_effector" or args.get("planning_method", "linear") != "linear":
                    raise ValueError("only linear end_effector moves supported")
                sign = {"above": 1, "below": -1}[args["relation"]]
                self.linear(self.tcp[:3, 3] + [0, 0, sign * positive(args["distance_m"], "distance_m")])
            elif skill == "PickUp" and set(args) <= {"target", "distance", "grasp_force"} and len(commands) == 1:
                self.pickup(args, locations, profile)
                self.steps.append(dict(atomic_action="observe", args={}))
            else:
                raise ValueError(f"unsupported skill, sequence or parameters: {skill}")


def preview(event, brain=None, profile=None):
    """Produce a local report and optional SDK envelope. Never submit it."""
    validate_event(event, "atomic_action")
    ref = dict(task_key=event["task_key"], event_id=event["event_id"])
    report = dict(**ref, observation_revision=event["observation_revision"],
                  result_revision=event["result_revision"], collision_checked=False, submitted=False)
    data = event["data"]
    if data["result"] and data["result"]["status"] == "failed":
        return dict(report, status="execution_failed")
    if not event["can_publish_plan"]:
        return dict(report, status="waiting_for_result")
    if brain is None:
        return dict(report, status="waiting_for_brain")
    validate_brain(brain)
    if any(brain[k] != report[k] for k in ("task_key", "observation_revision")):
        raise ValueError("brain and event refer to different tasks or observations")
    cfg, obs = data["device_config"], data["observation"]
    report["request_id"] = brain["task"]["request_id"]
    try:
        arm = Piper(cfg, obs, report)
        stats, targets = inspect_frames(cfg, obs, brain["targets"], arm.tcp, arm.tool)
        report.update(cameras=stats, targets=list(targets.values()))
        arm.compile(brain["task"]["commands"], targets, profile)
        plan = dict(message_type="plan", revision=event["next_plan_revision"], steps=arm.steps)
        validate_plan(plan, cfg)
        output = dict(**ref, output_type="plan", plan=plan)
        validate_output(output)
        return dict(report, status="preview_ready", ik_samples=arm.samples, output=output)
    except (IKError, ValueError, OSError, KeyError, IndexError, TypeError, OverflowError, np.linalg.LinAlgError) as exc:
        code = "ik_unreachable" if isinstance(exc, IKError) else "planning_failed"
        error = dict(code=code, message=(str(exc) or code)[:1000])
        output = dict(**ref, output_type="failed", error=error)
        validate_output(output)
        return dict(report, status="failed", output=output)
