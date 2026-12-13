"""UR5 仿真专用。关节角用 rad，基座系 TCP 用 m 和固定 XYZ 欧拉角（度）。"""
from .simulation import run_actions


def main(sim):
    # 接近苹果
    sim.move_joint(robot_id=1, joints=[-0.7948436, -1.8106068, 2.0642864, -1.8244758, -1.5707964, -0.7948436])
    # 下降至抓取点
    sim.move_linear(robot_id=1, pose=[0.3607493, -0.1763091, 0.3974585, -90.0000041, 1.5e-06, -90.0000002])
    sim.grasp(gripper_id=1, grasp_force=20.0, open_width=0.0)
    # 抬起苹果
    sim.move_linear(robot_id=1, pose=[0.3607493, -0.1763091, 0.4374585, -90.0000041, 1.5e-06, -90.0000002])
    # 搬运至篮子上方
    sim.move_joint(robot_id=1, joints=[0.1523002, -1.1847788, 0.9881565, -1.3741739, -1.5707963, 0.1523002])
    # 下降至释放点
    sim.move_linear(robot_id=1, pose=[0.6166711, 0.2302213, 0.553307, -90.0000041, 1.5e-06, -90.0000002])
    sim.release(gripper_id=1, open_width=0.085)
    # 撤回
    sim.move_linear(robot_id=1, pose=[0.6166711, 0.2302213, 0.633307, -90.0000041, 1.5e-06, -90.0000002])


if __name__ == "__main__":
    run_actions(main)
