"""按执行顺序构造任务树，叶节点 ID 对应 results.jsonl 的 command_id。"""
from .skills import atomic_skill, task_skill, run_skills


def main(apple=7, basket=12):
    return task_skill.PickAndPlace(
        arm="arm1",
        pickup=task_skill.PickUp(
            atomic_skill.approach("1.approach", target=apple),
            atomic_skill.pick("1.pick", target=apple, hold_force=25.0),
            atomic_skill.lift_up("1.lift_up", distance=0.04),
        ),
        placement=task_skill.PlaceOn(
            atomic_skill.approach("1.place.approach", target=basket),
            atomic_skill.put("1.place.put", target=basket),
            atomic_skill.retreat("1.place.retreat", target=basket),
        ),
    )


if __name__ == "__main__":
    run_skills(main())
