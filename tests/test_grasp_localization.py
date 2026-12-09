from types import SimpleNamespace
from unittest.mock import Mock

import mujoco
import numpy as np
import pytest

from demo.interaction import grasp_localization as loc
from demo.interaction.object_library import GraspResolutionError
from demo.interaction.visual_targets import infer_operation_ids
from demo.interaction.vlm_grasp import VLMGraspResolver
from sensors.camera import CameraFrame, CameraIntrinsics, CameraPose


def frame():
    return CameraFrame('global_camera', 0., 1, np.zeros((100, 100, 3), dtype=np.uint8),
                       np.ones((100, 100)), CameraIntrinsics(100, 100, 100., 100., 50., 50.),
                       CameraPose(np.zeros(3), np.eye(3), np.array([1., 0., 0., 0.])))


def point(x, y):
    return dict(pixel=dict(x=x, y=y), world_point=dict(x=0., y=0., z=-1.),
                confidence=.95, depth_m=1.)


def fixture(monkeypatch, responses):
    mask = np.zeros((100, 100), dtype=bool)
    mask[49:52,49:52] = True
    monkeypatch.setattr(loc, 'target_mask', lambda *a, **kw: mask)
    return SimpleNamespace(operation_id='2', grasp_attempts={}, closing_grasps=set(),
        backend=SimpleNamespace(get_camera_frame=lambda _: frame()),
        _restore_crop_pixel=VLMGraspResolver._restore_crop_pixel,
        estimator=SimpleNamespace(estimate_frame=Mock(side_effect=responses)))


def run(resolver):
    return loc.locate(resolver, 'Drawer', {}, target_id=9, handle=True, camera_id='global')


def test_wrong_target_then_valid_depth_in_new_crop(monkeypatch):
    r = fixture(monkeypatch, [point(0, 0), point(29, 29)])
    result, _ = run(r)
    assert result['pixel'] == {'x': 50, 'y': 50}
    calls = r.estimator.estimate_frame.call_args_list
    assert len(calls) == 2
    assert calls[1].args[0].rgb.shape[1] < calls[0].args[0].rgb.shape[1]
    assert '上次定位被拒绝' in calls[1].kwargs['instruction']
    assert not calls[0].kwargs['allow_axis_retry']


def test_depth_failure_global_and_wrist_share_three_attempts(monkeypatch):
    r = fixture(monkeypatch, [loc.InvalidPointDepth(0, 0, float('nan'), None, 100, 100), point(0, 0)])
    r.grasp_attempts['2'] = [dict(attempt=1, reason='全局观察未确认目标点')]
    with pytest.raises(GraspResolutionError) as exc:
        run(r)
    assert exc.value.details['error_code'] == 'GRASP_LOCALIZATION_FAILED'
    assert len(exc.value.details['attempts']) == 3
    with pytest.raises(GraspResolutionError):
        loc.locate(r, 'Drawer', {}, target_id=9, handle=True, camera_id='wrist', wrist=True)
    assert r.estimator.estimate_frame.call_count == 2


def test_missing_visible_surface_ends_before_vlm(monkeypatch):
    r = fixture(monkeypatch, [])
    monkeypatch.setattr(loc, 'target_mask', lambda *a, **kw: np.zeros((100, 100), bool))
    with pytest.raises(GraspResolutionError, match='可验证深度'):
        run(r)
    r.estimator.estimate_frame.assert_not_called()


def test_closing_selects_open_bar_not_closed_layer_or_table():
    model = mujoco.MjModel.from_xml_string("""<mujoco><worldbody><body name="cabinet">
      <body name="top"><joint type="slide" range="0 .2" axis="1 0 0"/>
        <geom name="graspable_handle_bar_top" type="box" size=".01 .01 .01" pos="0 0 -1"/></body>
      <body name="bottom"><joint type="slide" range="0 .2" axis="1 0 0"/>
        <geom name="graspable_handle_bar_bottom" type="box" size=".01 .01 .01" pos="0 0 -1"/></body>
      </body></worldbody></mujoco>""")
    data = mujoco.MjData(model)
    data.qpos[0] = .15
    mujoco.mj_forward(model, data)
    labels = np.zeros((100, 100), dtype=int)
    labels[50, 65] = model.body('top').id
    labels[50, 50] = model.body('bottom').id
    labels[40, 65] = model.body('top').id  # right link, wrong surface
    backend = SimpleNamespace(model=model, data=data, object_ids={'cabinet': model.body('cabinet').id},
                              camera_body_labels=lambda _: labels)
    mask = loc.target_mask(backend, frame(), 'cabinet', {}, handle=True, closing=True)
    assert np.argwhere(mask).tolist() == [[50, 65]]
    data.qpos[1] = .1
    with pytest.raises(GraspResolutionError, match='唯一确定'):
        loc.target_mask(backend, frame(), 'cabinet', {}, handle=True, closing=True)


def test_equal_target_approach_belongs_to_next_pick():
    commands = [dict(command_id=str(i), skill_name=skill, parameters={'target': 9})
                for i, skill in enumerate(('approach', 'pick', 'retreat', 'approach', 'pick'))]
    assert infer_operation_ids(commands) == {'0': '1', '1': '1', '2': '1', '3': '4', '4': '4'}


def test_three_wrong_surfaces_stop_before_planning(monkeypatch):
    r = fixture(monkeypatch, [point(0, 0)] * 3)
    with pytest.raises(GraspResolutionError) as exc:
        run(r)
    assert '3 次感知' in str(exc.value)
    records = exc.value.details['attempts']
    assert [a['attempt'] for a in records] == [1, 2, 3]
    assert all(a['reason'] and 'pixel' in a and 'world_point' in a for a in records)
    assert len({tuple(a['image_size']) for a in records}) == 3


def test_axis_reprompt_uses_same_budget(monkeypatch):
    initial = dict(point(50, 50), axis_status='invalid')
    r = fixture(monkeypatch, [initial, point(0, 0), point(0, 0)])
    result, _ = loc.locate(r, 'Bottle', {}, target_id=4, handle=True, camera_id='global')
    assert result['pixel'] == initial['pixel']
    assert result['localization_attempts'][0]['axis_fallback']
    assert r.estimator.estimate_frame.call_count == 3


def test_closing_grasp_is_scoped_to_held_object():
    from demo.interaction.visual_targets import picks_for_push
    cmds = [dict(command_id=str(i), skill_name=s, arm=a)
            for i, (s, a) in enumerate([('pick', 'left'), ('pick', 'right'),
                                       ('move_to', 'left'), ('push', 'left'),
                                       ('release', 'right'), ('push', 'right')])]
    assert picks_for_push(cmds) == {'0'}
