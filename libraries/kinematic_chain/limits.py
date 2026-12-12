"""Position limits shared by the planning chain and simulation importer."""
from math import pi


def simulation_joint_range(robot, joint, lower, upper):
    if robot.casefold() == "piper" and joint in {"joint1", "joint2", "joint3", "joint4", "joint5", "joint6"}:
        return -pi, pi
    return lower, upper
