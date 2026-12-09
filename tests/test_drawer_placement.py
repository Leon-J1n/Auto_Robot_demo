from types import SimpleNamespace

import mujoco
import numpy as np
import pytest

from demo.interaction.drawer_placement import opened_drawer
from demo.interaction.object_library import GraspResolutionError


def make_scene(travel=.14, second=0, reverse=False, apple_half_width=.02):
    axis, limits = ('-1 0 0', '-.3 0') if reverse else ('1 0 0', '0 .3')
    layers = ''.join(f"""
        <body name="layer{i}" pos="0 0 {height}">
          <joint name="rail{i}" type="slide" axis="{axis}" range="{limits}"/>
          <geom type="box" size=".15 .18 .005"/>
          <geom type="box" size=".005 .18 .05" pos=".15 0 .05"/>
          <geom type="box" size=".005 .18 .05" pos="-.15 0 .05"/>
          <geom type="box" size=".15 .005 .05" pos="0 .18 .05"/>
          <geom type="box" size=".15 .005 .05" pos="0 -.18 .05"/>
        </body>""" for i, height in enumerate([.2, .45]))
    model = mujoco.MjModel.from_xml_string(f"""<mujoco><worldbody>
      <body name="cabinet" pos=".32 -.1 .3" euler="0 0 37">
        <geom type="box" size=".16 .19 .01" pos="0 0 .6"/>{layers}
      </body><body name="fruit" pos=".7 0 .5"><freejoint/>
        <geom type="box" size="{apple_half_width} {apple_half_width} .03"/>
      </body></worldbody></mujoco>""")
    data = mujoco.MjData(model)
    for i, amount in enumerate((travel, second)):
        data.qpos[model.joint(f'rail{i}').qposadr[0]] = -amount if reverse else amount
    mujoco.mj_forward(model, data)
    return SimpleNamespace(model=model, data=data,
                           object_ids={k: model.body(k).id for k in ('cabinet', 'fruit')},
                           get_end_effector_pose=lambda: dict(position=[.69, 0, .54],
                                                              rotation_matrix=np.diag([1., -1., -1.])))


@pytest.mark.parametrize('reverse', [True, False])
@pytest.mark.parametrize('layer', [0, 1])
def test_release_centres_payload_over_exposed_floor(reverse, layer):
    # The other layer has small physics drift, and the grasp is off-centre.
    backend = make_scene(*([.14, .0003] if layer == 0 else [.0003, .14]), reverse=reverse)
    opening = opened_drawer(backend, 'cabinet')
    assert opening.joint == f'rail{layer}'
    assert np.linalg.det(opening.downward_rotation) == pytest.approx(1)
    np.testing.assert_allclose(opening.downward_rotation[:, 2], [0, 0, -1])
    result = opening.estimate(backend, 'fruit', np.eye(4))
    point = np.array(list(result['world_point'].values()))
    actual_center = point + opening.downward_rotation @ [.01, 0., .04]
    np.testing.assert_allclose((opening.axes @ actual_center)[:2], (opening.lower + opening.upper)/2)
    assert actual_center[2] - .03 == pytest.approx(opening.floor_z)
    # Lower limit is set by the actual stationary overhang, not the closed front plate.
    assert opening.upper[0] - opening.lower[0] == pytest.approx(.125)
    assert all(0 < h <= min(opening.rim_z-opening.floor_z+.01, .09) for h in result['placement_height_candidates_m'])
    seen = dict(zip('xyz', actual_center))
    assert opening.estimate(backend, 'fruit', np.eye(4), seen)['position_source'] == 'drawer_opening_rgbd'
    with pytest.raises(GraspResolutionError, match='视觉点'):
        opening.estimate(backend, 'fruit', np.eye(4), dict(seen, z=opening.rim_z+.1))


@pytest.mark.parametrize('travel, second', [(0, 0), (.14, .16)])
def test_requires_unique_open_layer(travel, second):
    with pytest.raises(GraspResolutionError, match='层数'):
        opened_drawer(make_scene(travel, second), 'cabinet')


def test_rejects_drawer_too_narrow_for_held_geometry():
    backend = make_scene(apple_half_width=.075)
    with pytest.raises(GraspResolutionError, match='无法容纳持物'):
        opened_drawer(backend, 'cabinet').estimate(backend, 'fruit', np.eye(4))


def test_missing_rgbd_uses_open_layer_for_all_downward_candidates(monkeypatch):
    from unittest.mock import Mock
    from demo.interaction import vlm_grasp as vg

    backend = make_scene(second=0.)
    backend.get_camera_frame = Mock(side_effect=ValueError('no RGB-D frame'))
    obj = {'object_id_in_scene': 9, 'object_name_in_scene': 'cabinet', 'components': [
        {'component_type': 'Semantic', 'properties': {'semantic_name': 'drawer'}},
        {'component_type': 'MetadataRef', 'properties': {'type': 'model', 'object_id': 25}}]}
    board = Mock()
    board.require_pose.return_value = {'position': [.32, -.1, .3], 'quaternion_xyzw': [0, 0, 0, 1]}
    board.visual_place_evidence.return_value = None
    def remember(name, pose, evidence):
        board.visual_place_evidence.return_value = evidence
    board.remember_visual_place.side_effect = remember
    resolver = vg.VLMGraspResolver(Mock(), board, backend,
        visual_targets=[{'target_id': 9, 'point_type': 'place', 'place_cycle_id': '6'}],
        command_point_types={'6': 'place'}, command_place_cycles={'6': '6'})
    resolver.set_command_context('6')
    monkeypatch.setattr(vg, 'control_from_grasp_frame', lambda _: np.eye(4))
    resolved = resolver.resolve(9, SimpleNamespace(scene={'objects': [obj]}),
                                {'gripper': {'holding': True, 'object_id': 'fruit'}})
    evidence = resolved['visual_estimate']
    assert evidence['position_source'] == 'drawer_opening_center'
    assert evidence['placement_center_fallback']['reason'] == 'no RGB-D frame'
    assert resolver._center_estimates(9) == []
    for candidate in resolved['candidates']:
        pose = np.asarray(candidate['world_from_grasp'])
        np.testing.assert_allclose(pose[:3, 2], [0, 0, -1])
        bottom = pose[2, 3] + evidence['drawer_opening']['held_bottom_offset_m']
        assert bottom == pytest.approx(evidence['drawer_opening']['floor_z'] + candidate['placement_height_offset_m'])


def test_valid_observed_floor_point_is_kept_ahead_of_center(monkeypatch):
    from unittest.mock import Mock
    from demo.interaction import vlm_grasp as vg

    backend = make_scene()
    opening = opened_drawer(backend, 'cabinet')
    xy = (opening.lower + opening.upper) / 2 + [0., .04]
    observed = dict(zip('xyz', np.r_[xy, opening.floor_z] @ opening.axes))
    monkeypatch.setattr(vg, 'control_from_grasp_frame', lambda _: np.eye(4))
    resolver = vg.VLMGraspResolver(Mock(), Mock(), backend)
    result = resolver._drawer_estimate(opening, {'world_point': observed, 'pixel': {'x': 7, 'y': 9}},
                                       {}, None, {'gripper': {'holding': True, 'object_id': 'fruit'}})
    assert result['position_source'] == 'drawer_opening_rgbd'
    assert result['rgbd_world_point'] == observed
    assert 'placement_center_fallback' not in result
