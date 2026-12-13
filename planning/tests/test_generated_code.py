import json
from pathlib import Path
import runpy

import mujoco
import numpy as np
import pytest

from demo.codegen import export_run, skill_source
from demo.codegen.replay import run_actions
from demo.codegen.skills import compile_commands, index_nodes, make_node
from demo.codegen.trace import PhysicsTrace


REQUESTS = Path(__file__).resolve().parents[2] / "requests"


@pytest.mark.parametrize("path", sorted(REQUESTS.glob("commands.*/commands.*.json")), ids=lambda p: p.name)
def test_skill_roundtrip(path, tmp_path):
    task = json.loads(path.read_text(encoding="utf8"))
    scene = json.loads((path.parent / task["scene_file"]).read_text(encoding="utf8"))
    nodes = [make_node(cmd, scene) for cmd in task["commands"]]
    objects = {str(o["object_id_in_scene"]): o["object_name_in_scene"] for o in scene["objects"]}
    script = tmp_path / "skill_chain.py"
    script.write_text(skill_source(nodes, objects), encoding="utf8")
    restored = runpy.run_path(str(script))["main"]()
    originals = {cmd["command_id"]: cmd for cmd in task["commands"]}
    assert compile_commands(restored, scene, originals) == task["commands"]


def test_nested_arm_actions_and_edit_validation():
    cmd = dict(skill_name="PickAndPlace", command_id="1", arm="arm2",
               parameters=dict(PickUp=dict(target=7, distance=.04), PlaceOn=dict(target=12)))
    root = make_node(cmd, {})
    edges = index_nodes([root], [dict(command_id="1.pick", arm=a) for a in [1, 2, 2]])
    assert root["children"][0]["children"][1]["action_indices"] == [1, 2]
    assert dict(kind="next_on_arm", source="1.1.3", target="1.2.1") in edges
    root["children"][0]["children"][0]["parameters"]["target"] = 99
    with pytest.raises(ValueError, match="expansion mismatch"):
        compile_commands([root], {}, {})


def test_replay_recorded_controls(tmp_path):
    xml = tmp_path / "model.xml"
    xml.write_text("""<mujoco><worldbody><body><joint name="j" type="slide" axis="1 0 0"/>
        <geom size=".1"/></body></worldbody><actuator><motor joint="j"/></actuator></mujoco>""")
    model = mujoco.MjModel.from_xml_path(str(xml))
    data = mujoco.MjData(model)
    trace = PhysicsTrace(model)
    events = [dict(step=i, arm=1, action="move_joint", args={"joints": [.1]}, command_id="1")
              for i in (0, 7, 1032)]
    trace.merge(events, 1, 7, 1025)
    assert len(trace.events) == 1 and trace.events[0]["step"] == 0
    for i in range(1025):
        data.ctrl[0] = .2 if i < 800 else -.1
        trace.sample(model, data)
        mujoco.mj_step(model, data)
    task = dict(commands=[dict(skill_name="move_to", arm="arm2", command_id="1",
                              parameters=dict(target="home"))])
    report = dict(success=True)
    export_run(tmp_path, report, task, {"objects": []}, trace, model, data, xml, cameras=False)
    assert report["generated_code"]["physics_steps"] == 1025
    script = tmp_path / "generated_code/atomic_actions.py"
    state = run_actions(script, runpy.run_path(str(script))["main"])
    np.testing.assert_array_equal(state.qpos, data.qpos)
    assert state.time == data.time and state.qpos[0] > 0
    with pytest.raises(ValueError, match="differs"):
        run_actions(script, lambda sim: sim.move_joint(robot_id=1, joints=[.1]))
    with pytest.raises(ValueError, match="Missing"):
        run_actions(script, lambda sim: None)


@pytest.mark.parametrize("success", [False, True])
def test_no_partial_bundle(tmp_path, success):
    report = dict(success=success)
    export_run(tmp_path, report, {}, {}, None, None, None, None, cameras=False)
    assert report["success"] == success
    assert ("code_export_error" in report) == success
    assert not list(tmp_path.iterdir())
