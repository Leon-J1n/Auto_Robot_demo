"""Small, example-specific syntax for composing the real PickAndPlace task."""
from functools import partial
import json
import os
import sys
from types import SimpleNamespace
from uuid import uuid4

from .simulation import ROOT, task, check_placement
from demo.run_demo import DEFAULT_SIMPLATFORM_LIBRARY, run
from skills.task_skill import expand_tasks


def leaf(name, command_id, **params):
    return dict(command_id=command_id, skill_name=name, parameters=params)


atomic_skill = SimpleNamespace(**{
    name: partial(leaf, name) for name in ("approach", "pick", "lift_up", "put", "retreat")
})


def branch(name, *children):
    return dict(skill_name=name, children=list(children))


def transfer(*, arm, pickup, placement):
    return dict(branch("PickAndPlace", pickup, placement), arm=arm)


task_skill = SimpleNamespace(PickAndPlace=transfer, PickUp=partial(branch, "PickUp"),
                             PlaceOn=partial(branch, "PlaceOn"))


def compile_task(tree):
    pickup, placement = tree["children"]
    if [tree["skill_name"], pickup["skill_name"], placement["skill_name"]] != [
            "PickAndPlace", "PickUp", "PlaceOn"]:
        raise ValueError("expected PickAndPlace(PickUp, PlaceOn)")
    leaves = pickup["children"] + placement["children"]
    command = dict(command_id="1", skill_name="PickAndPlace", arm=tree["arm"], depends_on=[],
                   parameters={"PickUp": {**pickup["children"][1]["parameters"],
                                          **pickup["children"][2]["parameters"]},
                               "PlaceOn": placement["children"][1]["parameters"]})
    # Preserve the repository's connected planning across all six phases.
    expanded = expand_tasks([command])[0]
    if len(pickup["children"]) != 3 or leaves != [
            {k: step[k] for k in ("skill_name", "command_id", "parameters")} for step in expanded]:
        raise ValueError("技能树与当前 PickAndPlace 展开结果不一致")
    return task([command])


def run_skills(tree):
    request = compile_task(tree)
    folder = ROOT / ".cache/apple_basket" / uuid4().hex
    folder.mkdir(parents=True)
    print("任务与执行记录", folder, flush=True)
    for name, data in (("skill_tree", tree), ("task", request)):
        (folder / f"{name}.json").write_text(json.dumps(data, indent=2), encoding="utf8")
    os.environ.setdefault("SIM_PLATFORM_LIBRARY", str(DEFAULT_SIMPLATFORM_LIBRARY))
    report = run(folder / "task.json", output_dir=folder / "output", viewer="--viewer" in sys.argv,
                 gpu=False, start_object_library=True)
    if not report["success"]:
        raise RuntimeError(report.get("error"))
    state = json.loads((folder / "output/snapshots/state.json").read_text(encoding="utf8"))
    check_placement(state["objects"])
