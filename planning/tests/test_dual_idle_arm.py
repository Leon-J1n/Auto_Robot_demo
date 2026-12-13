"""Exercise shared physics with deterministic candidate controls."""
import json
from unittest.mock import Mock

import numpy as np
import pytest

from demo import dual_arm


@pytest.mark.parametrize("active, spacing", [(1, 1.), (2, 1.), (2, .15)])
def test_idle_peer_is_stationary_and_collidable(tmp_path, monkeypatch, active, spacing):
    workers = Mock()
    workers.channels = [Mock(), Mock()]
    monkeypatch.setattr(dual_arm, 'CandidateWorkers', lambda: workers)
    monkeypatch.setattr('execution.output.trajectory_export.write_traj', Mock())
    monkeypatch.setattr('sensors.camera_mujoco.scene.load_scene_with_cameras',
                        lambda xml, _: (dual_arm.mujoco.MjModel.from_xml_path(str(xml)), {}))
    bindings, objects = [], []
    for i in (1, 2):
        name = f'arm{i}'
        bindings.append(dict(arm_name=name, arm_in_robot='arm1', object_id_in_scene=i))
        objects.append(dict(object_id_in_scene=i, object_name_in_scene=name, components=[
            dict(component_type='Transform', properties=dict(position=[i*spacing, 0, 0])),
            dict(component_type='RobotDriver', properties=dict(joint_sequence=['slide']))]))
        path = tmp_path / 'runtime' / name / 'output/runtime/mujoco'
        path.mkdir(parents=True)
        (path / 'scene.mjcf.xml').write_text(f"""
            <mujoco><asset/><worldbody><body name="{name}" pos="{i*spacing} 0 0">
              <joint name="slide" type="slide" axis="0 0 1"/>
              <geom type="sphere" size=".1"/>
            </body></worldbody>
            <actuator><motor name="motor" joint="slide"/></actuator></mujoco>""")
    (tmp_path / 'trajectories').mkdir()
    (tmp_path / 'snapshots').mkdir()
    initial = (np.array([.25]), np.zeros(1), False)
    controls = dict(samples=np.tile([0., 0., 10.], (50, 1)), error=None, arc=None, pose=None)
    workers.receive.side_effect = [initial, initial, dict(controls, command=None), dict(controls, command='go')]
    task = dict(request_id='test', commands=[
        dict(command_id='go', arm=f'arm{active}', skill_name='move_to', parameters=dict(target='home'))])
    scene = dict(scene_config=dict(arms=bindings), objects=objects)
    result = dual_arm.run_dual(task, scene, tmp_path, viewer=False)
    workers.channels[2-active].send.assert_not_called()
    if spacing < .2:
        assert result['interference_events']
        assert not result['execution_started']
        return
    assert result['success'], result
    frames = [json.loads(line)['scene_driver_joints'] for line in
              (tmp_path / 'trajectories/frames.jsonl').read_text().splitlines()]
    assert all(frame[str(3-active)]['slide'] == .25 for frame in frames)
    assert frames[-1][str(active)]['slide'] < .25
