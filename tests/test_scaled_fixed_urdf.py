from copy import deepcopy
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from collision.assets import mesh
from collision.assets.fixed_urdf import physics_object
from execution.resources.resolver import component, pose_matrix


@pytest.fixture
def fixed_model(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh, 'CACHE_ROOT', tmp_path / 'cache')
    # The object's X direction is the rotated link's negative local Y.
    source = tmp_path / 'fixture.urdf'
    source.write_text("""<robot name="shelf">
      <link name="base"/>
      <link name="leg">
        <visual><geometry><mesh filename="leg.obj" scale="2 3 1"/></geometry></visual>
        <collision><origin xyz="1 2 3"/><geometry><box size="1 2 3"/></geometry></collision>
      </link>
      <joint name="mount" type="fixed"><parent link="base"/><child link="leg"/>
        <origin xyz="4 5 6" rpy="0 0 1.5707963267948966"/>
      </joint>
    </robot>""")
    (tmp_path / 'leg.obj').touch()
    obj = {'object_name_in_scene': 'Shelf', 'components': [
        {'component_type': 'Transform', 'properties': {'position': [4, 3, 2], 'scale': [.5, 1, 2]}},
        {'component_type': 'AssetRef', 'properties': {'asset_path': source.name}},
    ]}
    return source, obj


def test_fixed_joint_geometry_matches_local_axes_and_preserves_source(fixed_model):
    source, obj = fixed_model
    before, original = source.read_bytes(), deepcopy(obj)
    prepared = physics_object(obj, source.parent)
    path = Path(component(prepared, 'AssetRef')['asset_path'])
    tree = ET.parse(path)
    def attr(tag, key):
        return np.fromstring(tree.find(tag).get(key), sep=' ')
    np.testing.assert_allclose(attr('joint/origin', 'xyz'), [2, 5, 12])
    np.testing.assert_allclose(attr('.//collision/origin', 'xyz'), [1, 1, 6])
    np.testing.assert_allclose(attr('.//box', 'size'), [1, 1, 6])
    np.testing.assert_allclose(attr('.//mesh', 'scale'), [2, 1.5, 2])
    assert tree.find('.//mesh').get('filename') == str(source.parent / 'leg.obj')
    assert component(prepared, 'Transform')['scale'] == [1, 1, 1]
    np.testing.assert_allclose(pose_matrix(prepared)[:3, 3], [4, 3, 2])
    assert physics_object(obj, source.parent) == prepared
    assert obj == original and source.read_bytes() == before
    component(obj, 'Transform')['scale'] = [1, 1, 1]
    assert physics_object(obj, source.parent) is obj


@pytest.mark.parametrize(('old', 'new', 'error'), [
    ('type="fixed"', 'type="prismatic"', 'Scaled articulated'),
    ('1.5707963267948966', '0.65', 'shear'),
    ('<box size="1 2 3"/>', '<sphere radius="1"/>', 'cannot represent'),
])
def test_unsupported_transform_fails_before_physics(fixed_model, old, new, error):
    source, obj = fixed_model
    source.write_text(source.read_text().replace(old, new))
    with pytest.raises(ValueError, match=error):
        physics_object(obj, source.parent)
    assert not (source.parent / 'cache').exists()
