from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest

from collision.proxy import simplify_snapshot
from libraries.curobo.conversion.runtime import PAYLOAD_LINK, convert_runtime
from libraries.curobo.live_attachment import LiveAttachment
from libraries.curobo.runtime_policy import export_runtime
from planning.tests.test_curobo_policy import scene


def test_grasp_release_and_measured_drift_reuse_the_robot(tmp_path):
    with scene() as (runtime, checker, _):
        def snapshot():
            return simplify_snapshot(export_runtime(runtime, checker, {'safety_distance': .003}, tmp_path))

        def convert(raw):
            return convert_runtime({'_runtime_collision': raw}, tmp_path)

        empty = snapshot()
        controller = runtime.gripper_controller
        empty['planning_mount'] = {'parent': controller.base_id}
        original = convert(empty)
        controller.held_name = 'payload'
        held = snapshot()
        root = runtime.object_ids['payload']
        mount = dict(parent=controller.base_id, body=root, matrix=controller.relative_pose.tolist())
        held['planning_mount'] = mount
        attached = convert(held)
        drift = deepcopy(held)
        next(b for b in drift['bodies'] if b['id'] == root)['matrix'][0][3] += .2
        drift['body_world'][str(root)][0][3] += .2
        after_drift = convert(drift)
        assert attached['robot_key'] == after_drift['robot_key'] == original['robot_key']
        assert attached['live_attachment']['spheres']
        assert attached['live_attachment']['spheres'] == after_drift['live_attachment']['spheres']
        assert len(original['world_geoms']) > len(attached['world_geoms'])
        assert not original['live_attachment']['spheres']


def test_phase_changes_and_release_update_existing_native_rows():
    torch = pytest.importorskip('torch')
    # One robot sphere, two usable payload slots, one disabled sentinel.
    slots = torch.tensor([1, 2, 3])
    balls = torch.zeros(4, 4)
    pairs = torch.tensor([[0, 1], [0, 2], [0, 3]], dtype=torch.int16)
    params = SimpleNamespace(link_name_to_idx_map={'arm': 0, PAYLOAD_LINK: 1},
                             link_sphere_idx_map=torch.tensor([0, 1, 1, 1]), link_spheres=balls,
                             get_sphere_index_from_link_name=lambda _: slots,
                             update_link_spheres=lambda _, value: balls.index_copy_(0, slots, value))
    kin = SimpleNamespace(config=SimpleNamespace(kinematics_config=params),
                          get_self_collision_config=lambda: SimpleNamespace(collision_pairs=pairs))
    attachment = LiveAttachment(kin)
    live = {'fixed_transforms': {}, 'spheres': [[.2, 0, 0, .02]], 'geom_ids': [5]}
    converted = {'geometry_links': {'arm': 2, PAYLOAD_LINK: -1}, 'live_attachment': live}
    policy = {'margin': .003, 'overrides': {}, 'allowed': {(2, 5)}}
    attachment.update(kin, converted, policy)
    assert torch.all(pairs == 3)
    assert converted['sphere_geometry_ids'] == [2, 5, -1, -1]
    policy['allowed'].clear()
    attachment.update(kin, converted, policy)
    assert pairs.tolist() == [[0, 1], [3, 3], [3, 3]]
    assert np.isclose(balls[1, 3].item(), .02)
    live.update(spheres=[], geom_ids=[])
    attachment.update(kin, converted, policy)
    assert torch.all(pairs == 3)
    assert torch.all(balls[slots, 3] < 0)
