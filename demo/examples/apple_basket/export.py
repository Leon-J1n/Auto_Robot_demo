"""Generate the two example programs from a successful single PickAndPlace run."""
import json
from pathlib import Path
import sys

import numpy as np

from execution.config import gripper_settings
from skills.task_skill import expand_tasks
from .simulation import HERE, SCENE, base_pose, simulation


def export(output):
    def read(path):
        return json.loads((output / path).read_text(encoding="utf8"))

    summary = read("summary.json")
    rows = [json.loads(line) for line in (output / "commands/results.jsonl").read_text(encoding="utf8").splitlines()]
    request = read("../task.json")
    command, = request["commands"]
    params = command["parameters"]
    if (not summary["success"] or summary["request_id"] != request["request_id"]
            or Path(request["scene_file"]).resolve() != SCENE.resolve()
            or command["skill_name"] != "PickAndPlace" or command["arm"] != "arm1"
            or command["command_id"] != "1" or params["PickUp"]["target"] != 7
            or params["PlaceOn"] != {"target": 12}
            or set(params["PickUp"]) != {"target", "hold_force", "distance"}):
        raise ValueError("需要本示例一次完整成功的 PickAndPlace 执行记录")
    steps = expand_tasks([command])[0]
    if (len(steps) != len(rows) or any(
            not row["success"] or row["command_id"] != step["command_id"]
            or row["skill_name"] != step["skill_name"] for row, step in zip(rows, steps))):
        raise ValueError("执行记录与任务展开结果不匹配")
    gripper = gripper_settings(params["PickUp"])
    paths = {"hold_force": gripper["hold_force"]}
    actions = []
    labels = ["接近苹果", "下降至抓取点", "抬起苹果", "搬运至篮子上方", "下降至释放点", "撤回"]
    with simulation() as sim:
        for i, row in enumerate(rows):
            meta = row["trajectory"]
            path = (output / meta["data_file"]).resolve()
            if not path.is_relative_to(output.resolve()):
                raise ValueError("trajectory outside output")
            data = read(path)[meta["data_key"]]
            kind = meta["path_type"]
            if kind not in ("joint", "linear"):
                raise ValueError(kind)
            key = f"{i}_{kind}"
            q = paths[key] = np.asarray(data["time_parameterized_waypoints"])
            paths[key + "_t"] = np.asarray(data["timestamps"])
            arg = "joints" if kind == "joint" else "pose"
            target = q[-1] if kind == "joint" else base_pose(sim, q[-1])
            actions.append(f"    # {labels[i]}\n    sim.move_{kind}(robot_id=1, {arg}={target.round(7).tolist()})")
            if i == 1:
                actions.append(f"    sim.grasp(gripper_id=1, grasp_force={gripper['grasp_force']}, open_width=0.0)")
            elif i == 4:
                actions.append(f"    sim.release(gripper_id=1, open_width={sim.gripper_controller.maximum_width})")

    np.savez_compressed(HERE / "paths.npz", **paths)
    source = '''"""UR5 仿真专用。关节角用 rad，基座系 TCP 用 m 和固定 XYZ 欧拉角（度）。"""
from .simulation import run_actions


def main(sim):
''' + "\n".join(actions) + '''


if __name__ == "__main__":
    run_actions(main)
'''
    (HERE / "atomic_actions.py").write_text(source, encoding="utf8")
    lines = []
    for role, parent, children in (("pickup", "PickUp", steps[:3]), ("placement", "PlaceOn", steps[3:])):
        lines.append(f"        {role}=task_skill.{parent}(")
        for step in children:
            args = []
            for name, value in step["parameters"].items():
                literal = {7: "apple", 12: "basket"}[value] if name == "target" else repr(value)
                args.append(f"{name}={literal}")
            lines.append(f'            atomic_skill.{step["skill_name"]}("{step["command_id"]}", {", ".join(args)}),')
        lines.append("        ),")
    source = '''"""按执行顺序构造任务树，叶节点 ID 对应 results.jsonl 的 command_id。"""
from .skills import atomic_skill, task_skill, run_skills


def main(apple=7, basket=12):
    return task_skill.PickAndPlace(
        arm="arm1",
''' + "\n".join(lines) + '''
    )


if __name__ == "__main__":
    run_skills(main())
'''
    (HERE / "skill_chain.py").write_text(source, encoding="utf8")


if __name__ == "__main__":
    export(Path(sys.argv[1]))
