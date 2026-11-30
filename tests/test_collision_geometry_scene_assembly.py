import tempfile
from pathlib import Path

from demo.scene.assembler import SceneAssembler
from execution.resources import component


def test_scene_collision_geometry_selection_survives_ols_assembly(tmp_path):
    robot = {
        'components': [
            {'component_type': 'RobotDriver', 'properties': {'allowed_arm_environment_names': []}},
            {'component_type': 'RobotModelRef', 'properties': {
                'collision_geometry': {'backend': 'cuacd', 'max_convex_hulls': 8}}},
        ]
    }
    (tmp_path / 'arm.urdf').write_text(
        '<robot name="arm"><link name="base"/></robot>', encoding='utf-8')
    result = SceneAssembler(tmp_path, None)._robot_model_ref(robot, 'arm.urdf', [], None)
    expected = {'backend': 'cuacd', 'max_convex_hulls': 8}
    assert result['collision_geometry'] == expected
    assert component(robot, 'RobotModelRef')['collision_geometry'] == expected
