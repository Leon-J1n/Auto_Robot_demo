from unittest.mock import Mock

import numpy as np

from libraries.curobo.pose_search import select_pose_path


def score(points):
    travel = np.abs(np.diff(points, axis=0)).sum()
    return (travel, travel)


def ranked(*goals):
    paths = [np.array([[0.], [goal]]) for goal in goals]
    return [(score(path), path) for path in paths]


def test_blocked_preferred_seed_gets_a_detour_before_a_distant_direct_goal():
    calls = []
    def direct(points):
        calls.append(('direct', points[-1, 0]))
        return None if points[-1, 0] == 1 else {'positions': points}

    def detour(points):
        calls.append(('detour', points[-1, 0]))
        return {'positions': np.array([[0.], [-.2], [1.]])}

    def stages():
        yield ranked(1, 3), True
        raise AssertionError('an acceptable validated detour does not need IK refinement')

    best, stats = select_pose_path(stages(), direct=direct, detour=detour, path_score=score,
                                   quality_met=lambda cost, _: cost[0] <= 2, deadline=float('inf'))
    assert calls == [('direct', 1), ('detour', 1)]
    assert stats['ik_graph_attempts'] == 1
    assert np.isclose(best[0][0], 1.4)


def test_long_detour_competes_on_actual_travel_and_original_seed_is_not_retried():
    direct = Mock(side_effect=[None, {'positions': np.array([[0.], [3.]])}])
    detour = Mock(return_value={'positions': np.array([[0.], [-5.], [1.]])})
    best, _ = select_pose_path([(ranked(1, 3), True), (ranked(1, 3), False)], direct=direct,
                               detour=detour, path_score=score, quality_met=lambda s, _: s[0] <= 2,
                               deadline=float('inf'))
    assert best[0][0] == 3
    assert direct.call_count == 2
    assert detour.call_count == 1


def test_direct_only_continues_to_next_feasible_goal():
    direct = Mock(side_effect=[None, {'positions': np.array([[0.], [3.]])}])
    best, stats = select_pose_path([(ranked(1, 3), False)], direct=direct, detour=None,
                                   path_score=score, quality_met=lambda *_: False, deadline=float('inf'))
    assert best[0][0] == 3
    assert stats['ik_graph_attempts'] == 0
