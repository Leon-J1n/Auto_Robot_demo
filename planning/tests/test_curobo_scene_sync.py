from copy import deepcopy
import json
from unittest.mock import patch

import mujoco

from libraries.curobo.client import CuroboClient
from libraries.curobo.conversion.runtime import convert_runtime, update_runtime_poses
from libraries.curobo.runtime_policy import export_runtime
from libraries.curobo.scene_sync import SceneBaseline
from planning.tests.test_curobo_policy import scene


def wire(value):
    return json.loads(json.dumps(value, allow_nan=False))


def test_live_deltas_match_full_scene_and_conversion_through_grasp_and_release(tmp_path):
    with scene() as (runtime, checker, _):
        checker.enable_planning_proxy()
        sender, worker = SceneBaseline(), SceneBaseline()
        converted = None
        robot_keys = set()
        for phase in ('initial', 'move', 'allow', 'grasp', 'carry', 'release', 'unchanged'):
            if phase in ('move', 'carry'):
                runtime.data.qpos[0] += .1
                runtime.data.qpos[1] += .02
            elif phase == 'allow':
                checker.allowed_target_names = {'target'}
            elif phase in ('grasp', 'release'):
                runtime.gripper_controller.held_name = 'payload' if phase == 'grasp' else None
            mujoco.mj_forward(runtime.model, runtime.data)
            current = export_runtime(runtime, checker, {'safety_distance': .003}, tmp_path, _for_gpu=True)
            assert checker.planning_proxy.self_pairs is None
            message = wire(sender.message(current))
            previous = worker.snapshot
            assert worker.accept(message)
            sender.revision, sender.snapshot = message['revision'], current
            assert worker.snapshot == wire(current)
            full = convert_runtime({'_runtime_collision': wire(current)}, tmp_path)
            if phase == 'initial':
                assert 'full' in message
            else:
                assert 'full' not in message
                incremental = update_runtime_poses(previous, worker.snapshot, converted, message['edits'])
                if phase in ('move', 'unchanged', 'carry'):
                    assert incremental == full
                if incremental is not None:
                    assert incremental == full
                if phase == 'move':
                    assert previous != worker.snapshot
                    assert len(json.dumps(message)) < len(json.dumps(current))
                    assert not any('spheres' in path for path, *_ in message['edits'])
                if phase == 'unchanged':
                    assert message['edits'] == []
            converted = full
            robot_keys.add(full['robot_key'])
            assert bool(full['live_attachment']['spheres']) == (phase in ('grasp', 'carry'))
        assert len(robot_keys) == 1
        checker.planning_proxy.prepare({'safety_distance': .003})
        assert checker.planning_proxy.self_pairs is not None


def test_client_reseeds_replaced_worker_and_keeps_ack_on_planning_failure(tmp_path):
    state = {'schema_version': 1, 'policy': {'a': 1}, 'geometries': []}
    baseline, worker = SceneBaseline(), SceneBaseline()
    client = CuroboClient({'cache_dir': str(tmp_path)})
    sent = []

    def serve(op, request, scene_sync):
        sent.append('full' if 'full' in scene_sync else 'delta')
        if not worker.accept(wire(scene_sync)):
            error = RuntimeError('missing base')
            error.curobo_error = {'error_code': 'CUROBO_SCENE_SYNC_MISS'}
            raise error
        if request.get('fail'):
            error = RuntimeError('infeasible')
            error.curobo_error = {'error_code': 'CUROBO_FAILED', 'scene_revision': worker.revision}
            raise error
        return {'diagnostics': {}} if op == 'plan' else {}

    import pytest
    with patch.object(client, 'call', serve), client:
        scene_arg = {'_runtime_collision': state}
        client.prepare(scene_arg, request={}, scene_sync=baseline)
        worker = SceneBaseline()
        scene_arg = {'_runtime_collision': {**state, 'policy': {'b': 2}}}
        client.plan({}, scene_arg, scene_sync=baseline)
        assert worker.snapshot == scene_arg['_runtime_collision']
        scene_arg = {'_runtime_collision': {**state, 'policy': {'c': 3}}}
        with pytest.raises(RuntimeError, match='infeasible'):
            client.plan({'fail': True}, scene_arg, scene_sync=baseline)
        assert client.plan({}, scene_arg, scene_sync=baseline)['diagnostics']['scene_sync']['edits'] == 0
        assert sent == ['full', 'delta', 'full', 'delta', 'delta']


def test_pose_patch_falls_back_on_structural_changes(tmp_path):
    with scene() as (runtime, checker, _):
        checker.enable_planning_proxy()
        initial = export_runtime(runtime, checker, {}, tmp_path, _for_gpu=True)
        converted = convert_runtime({'_runtime_collision': initial}, tmp_path)
        resized = deepcopy(initial)
        obstacle = next(g for g in resized['geometries'] if not g['robot'])
        obstacle['size'][0] *= 2
        base = SceneBaseline()
        base.accept(base.message(initial))
        edits = base.message(resized)['edits']
        assert update_runtime_poses(initial, resized, converted, edits) is None
        assert base.accept(wire(base.message(resized)))
        assert base.snapshot == resized


def test_planner_prepare_and_plan_share_the_live_scene_session(tmp_path):
    from planning.planners.curobo.planner import CuroboPlanner

    seen = []
    def serve(op, *, request, scene_sync):
        seen.append(scene_sync)
        return {} if op == 'prepare' else {
            'planning_time': .001, 'diagnostics': {'gpu_collision_validation': True}}

    with scene() as (runtime, checker, _), CuroboClient({'cache_dir': str(tmp_path)}) as client:
        runtime.resources.robot_object = {'object_id_in_scene': 'arm'}
        checker.enable_planning_proxy()
        planner = CuroboPlanner(robot_runtime=runtime, collision_checker=checker, client=client)
        request = {'target': {'type': 'joint', 'joint_positions': [.4]}}
        with patch.object(client, 'call', serve):
            planner.prepare(request=request)
            runtime.data.qpos[1] += .01
            mujoco.mj_forward(runtime.model, runtime.data)
            result = planner.plan(request)
        assert result['success'], result['error']
        assert 'full' in seen[0] and seen[1]['base'] == seen[0]['revision']
        assert seen[1]['edits'] and result['timing']['scene_snapshot'] > 0
