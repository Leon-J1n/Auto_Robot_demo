from types import SimpleNamespace

import numpy as np
import pytest
from scipy.spatial.transform import Rotation

from demo.dual_workers import CandidateFailure, CandidateWorkers
from libraries.kinematic_chain.model import ChainRobotModel
from planning import PlanningError
from skills.task_skill.PickAndPlace import _reachable_candidates


def send_large_trace(*, channel):
    channel.send({'command': 'sibling', 'samples': b'x' * 2_000_000})
    channel.recv()


def fail_after_signal(signal, *, channel):
    signal.wait(5)
    channel.send(dict(command='failed', error=dict(error_code='TARGET_POSE_UNREACHABLE')))
    channel.recv()


def test_peer_failure_surfaces_while_waiting_on_idle_arm():
    from multiprocessing import Event
    ready = Event()
    workers = CandidateWorkers()
    try:
        workers.start(send_large_trace, ())
        workers.start(fail_after_signal, (ready,))
        assert workers.receive(0)['command'] == 'sibling'
        ready.set()
        with pytest.raises(CandidateFailure) as exc:
            workers.receive(0)
        assert exc.value.error['arm'] == 'arm2'
        assert exc.value.error['error_code'] == 'TARGET_POSE_UNREACHABLE'
    finally:
        workers.close()


def test_cancel_worker_blocked_writing_large_trace():
    workers = CandidateWorkers()
    workers.start(send_large_trace, ())
    workers.close()


def ordered_packets(*, channel):
    channel.send(dict(command='pour', error=dict(error_message='retry this candidate')))
    assert channel.recv() == 'retry'
    channel.send('replanned')


def test_pour_retries_are_delivered_to_scheduler():
    workers = CandidateWorkers(retryable=['pour'])
    try:
        workers.start(ordered_packets, ())
        assert workers.receive(0)['error']
        workers.channels[0].send('retry')
        assert workers.receive(0) == 'replanned'
        workers.finish()
    finally:
        workers.close()


def test_workspace_proof_keeps_reachable_poses_and_ik_tolerance():
    transform = np.eye(4)
    transform[:3, :3] = Rotation.from_euler('z', .8).as_matrix()
    transform[:3, 3] = [2., -1., .5]
    robot = ChainRobotModel(dict(H_rows=[[0, 0, 1], [0, 1, 0]],
        P_rows=[[.1, 0, .2], [.4, 0, 0], [0, 0, .2]], joint_names=['a', 'b'],
        joint_limits=[[-3, 3], [-3, 3]], R_zero=Rotation.from_euler('x', .6).as_matrix()),
        world_from_base=transform)
    kin = SimpleNamespace(robot=robot, ik_validation=dict(position_tolerance_m=.01, orientation_tolerance_rad=.05))
    pose = np.eye(4)
    fk = robot.forward([0., .4])
    pose[:3, :3], pose[:3, 3] = fk['rotation_matrix'], fk['position']
    pose[:3, 3] += .009 * transform[:3, 0]
    near = dict(world_from_control=pose.tolist())
    far = pose.copy()
    far[2, 3] += 3
    outside = dict(world_from_control=far.tolist())
    assert _reachable_candidates(kin, [outside, near], 'put.endpoint', 9) == [near]
    with pytest.raises(PlanningError) as exc:
        _reachable_candidates(kin, [outside], 'put.endpoint', 9)
    assert exc.value.code == 'TARGET_POSE_UNREACHABLE'
    assert exc.value.details['phase'] == 'put.endpoint'
