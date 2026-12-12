import unittest
from unittest.mock import Mock

import numpy as np
from scipy.spatial.transform import Rotation

from demo.dual_arm import (ControlTrace, Interference, PourConfigurationFailure, _earlier_descent_stop,
                           _preview_pour_candidates, _timeline, _validated_groups)
from skills.atomic_skill.pour import (_limit_pour_speed, _outlet_drops, _staging_offset,
                                      pour_configuration_order, pour_hold_time_s, pour_speed_deg_s)
from skills.task_skill import expand_dual_tasks


class DualArmSchedulingTests(unittest.TestCase):
    def test_continuous_approach_marks_arrival_inside_the_same_control_trace(self):
        trace = ControlTrace(None, {})
        trace.samples = [None] * 20
        trace.arc = dict(staging_weights=[1., .25, 0.], waypoint_starts=[],
                         angles=[0., 15., 30., 35., 40.], stop=40., descent_start=30.)
        for offset in (0, 18, 33, 45):
            trace.begin_pour_waypoint(offset)
        self.assertEqual(trace.arc['full_tilt_start'], 53)
        self.assertIsNone(_earlier_descent_stop(trace.arc, 52))
        self.assertEqual(_earlier_descent_stop(trace.arc, 54), 30.)

    def test_pour_positions_both_held_objects_and_finishes_after_tilt(self):
        scene = {'objects': [dict(object_id_in_scene=10, object_name_in_scene='Bottle'),
                             dict(object_id_in_scene=15, object_name_in_scene='Mug')]}
        command = dict(command_id='serve', pouring_arm='arm1', receiving_arm='arm2', skill_name='Pour',
                       depends_on=['pickup'], parameters=dict(source=15, target=10, gripper_configuration='orthogonal'))
        before = dict(command_id='pickup', arm='arm1', skill_name='PickUp', parameters={'target': 15})
        after = dict(command_id='place', arm='arm1', skill_name='PlaceOn', parameters={'target': 15},
                     depends_on=['serve'])
        steps = expand_dual_tasks([before, command, after], scene)
        self.assertEqual(_timeline(steps), [['pickup'], ['serve.stage', 'serve.receive'], ['serve.tilt'], ['place']])
        receive, stage, pour = steps[1:-1]
        self.assertEqual([(s['skill_name'], s['arm']) for s in (receive, stage, pour)],
                         [('move_to', 'arm2'), ('move_to', 'arm1'), ('pour', 'arm1')])
        self.assertEqual(pour['parameters']['target_pose_from'], receive['command_id'])
        self.assertEqual(pour['parameters']['staging_pose_from'], stage['command_id'])
        self.assertEqual((pour['parameters']['source'], pour['parameters']['target']), ('Mug', 'Bottle'))
        self.assertEqual(pour['parameters']['gripper_configuration'], 'orthogonal')
        self.assertEqual(pour['parameters']['pour_speed_deg_s'], 25.)
        self.assertEqual(pour['parameters']['pour_hold_time_s'], 2.)
        command['parameters']['pour_hold_time_s'] = .75
        self.assertEqual(expand_dual_tasks([command], scene)[-1]['parameters']['pour_hold_time_s'], .75)

    def test_pour_hold_time_is_nonnegative_and_can_be_zero(self):
        self.assertEqual(pour_hold_time_s({'pour_hold_time_s': 0}), 0.)
        for value in (-1, True, float('nan'), float('inf'), '2'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'pour_hold_time_s'):
                pour_hold_time_s({'pour_hold_time_s': value})

    def test_pour_speed_stretches_the_entire_arc_to_bound_its_fastest_interval(self):
        kin = Mock()
        kin.forward.side_effect = lambda q: {'rotation_matrix': Rotation.from_euler('x', q[0], degrees=True).as_matrix()}
        trajectory = dict(time_parameterized_waypoints=[[30.], [32.], [42.], [44.]],
                          timestamps=[0., .1, .2, .3], duration=.3)
        _limit_pour_speed(trajectory, kin, 20.)
        np.testing.assert_allclose(trajectory['timestamps'], [0., .5, 1., 1.5])
        self.assertAlmostEqual(trajectory['duration'], 1.5)
        _limit_pour_speed(trajectory, kin, 50.)
        self.assertAlmostEqual(trajectory['duration'], 1.5)

    def test_pour_speed_requires_positive_finite_degrees_per_second(self):
        for invalid in (0, -1, float('nan'), float('inf'), True, '10'):
            with self.subTest(speed=invalid), self.assertRaisesRegex(ValueError, 'pour_speed_deg_s'):
                pour_speed_deg_s({'pour_speed_deg_s': invalid})
        self.assertEqual(pour_speed_deg_s({'pour_speed_deg_s': 12.5}), 12.5)

    def test_pour_requires_two_explicit_distinct_arms(self):
        for roles, message in [
            ({'receiving_arm': 'arm1'}, 'Pour.pouring_arm'),
            ({'pouring_arm': 'arm2'}, 'Pour.receiving_arm'),
            ({'pouring_arm': 'arm3', 'receiving_arm': 'arm1'}, 'Pour.pouring_arm'),
            ({'pouring_arm': 'arm2', 'receiving_arm': 'arm3'}, 'Pour.receiving_arm'),
            ({'pouring_arm': 'arm1', 'receiving_arm': 'arm1'}, 'different arms'),
        ]:
            command = dict(command_id='serve', skill_name='Pour', parameters=dict(source=10, target=15), **roles)
            with self.subTest(roles=roles), self.assertRaisesRegex(ValueError, message):
                expand_dual_tasks([command], {'objects': []})

    def test_staging_follows_tilt_line_on_side_of_pinch_center(self):
        axis = np.array([3., 4., 0.]) / 5.
        tilt = np.array([.8, -.6, 0.])
        for side in (-1., 1.):
            # A side grasp also has displacement perpendicular to the tilt line.
            pinch = side * .04 * tilt + .07 * axis + [0., 0., -.09]
            np.testing.assert_allclose(_staging_offset(axis, pinch), side * .06 * tilt)
        np.testing.assert_allclose(_staging_offset(axis, .07 * axis), -.06 * tilt)

    def test_pour_height_profile_preserves_prefix_and_holds_to_end(self):
        angles = np.arange(0., 101., 5.)
        full = _outlet_drops(angles, 30., 100., .20, 100.)
        limited = _outlet_drops(angles, 30., 100., .20, 65.)
        np.testing.assert_array_equal(full[angles <= 30], 0.)
        self.assertAlmostEqual(full[-1], .10)
        self.assertAlmostEqual(limited[-1], .05)
        np.testing.assert_array_equal(limited[angles <= 65], full[angles <= 65])
        np.testing.assert_array_equal(limited[angles >= 65], limited[-1])
        self.assertTrue(np.all(np.diff(full) >= 0.))

    def test_collision_late_in_held_height_arc_shortens_descent_again(self):
        arc = dict(angles=[0., 30., 60., 90., 100.], stop=90., descent_start=30.,
                   waypoint_starts=[10, 20, 30, 40])
        self.assertIsNone(_earlier_descent_stop(arc, 18))
        self.assertEqual(_earlier_descent_stop(arc, 24), 30.)
        self.assertEqual(_earlier_descent_stop(arc, 45), 60.)
        configs = {'4': 'opposed'}
        retry = Mock()
        check = Mock(side_effect=[PourConfigurationFailure('4', 'payload contact', 60.), None])
        orders = {'4': pour_configuration_order({'gripper_configuration': 'opposed'})}
        _preview_pour_candidates([(0, '4')], check, configs, retry, [], 7., orders)
        retry.assert_called_once_with('4', 60.)
        self.assertEqual(configs['4'], 'opposed')

    def test_full_descent_in_other_configuration_precedes_shortening(self):
        configs = {'4': 'orthogonal'}
        retry = Mock()
        check = Mock(side_effect=[PourConfigurationFailure('4', 'IK', 50.), None])
        orders = {'4': pour_configuration_order({'gripper_configuration': 'orthogonal'})}
        _preview_pour_candidates([(0, '4')], check, configs, retry, [], 10., orders)
        retry.assert_called_once_with('4')
        self.assertEqual(configs['4'], 'opposed')

    def test_shorter_candidates_from_both_configurations_remain_available(self):
        configs = {'4': 'opposed'}
        tried = []
        def retry(cid, stop=None):
            tried.append((configs[cid], stop))
        check = Mock(side_effect=[PourConfigurationFailure('4', 'IK', 50.),
                                  PourConfigurationFailure('4', 'contact', 65.),
                                  PourConfigurationFailure('4', 'IK', 45.), None])
        _preview_pour_candidates([(0, '4')], check, configs, retry, [], 10., {'4': pour_configuration_order({})})
        self.assertEqual(tried, [('orthogonal', None), ('orthogonal', 65.), ('opposed', 50.)])

    def test_pour_planning_time_includes_preflight_and_discarded_attempts(self):
        from demo.run_demo import _command_planning_time
        row = dict(target_preparation_s=.25, retry_planning_s=2., substeps=[
            dict(phase='tilt', result=dict(timing=dict(pre_execution_total=.75, execution=8.)))])
        self.assertEqual(_command_planning_time(row), 3.)

    def test_default_pour_retries_only_the_failed_configuration(self):
        batch = [(1, '4')]
        order = pour_configuration_order({})
        self.assertEqual(order, ('opposed', 'orthogonal'))
        configs = {'4': order[0]}
        attempts = []
        check = Mock(side_effect=[PourConfigurationFailure('4', 'outlet drift'), None])
        retry = Mock()
        _preview_pour_candidates(batch, check, configs, retry, attempts, 10.5, {'4': order})
        retry.assert_called_once_with('4')
        self.assertEqual([call.args for call in check.call_args_list], [(batch,), (batch,)])
        self.assertEqual(configs, {'4': 'orthogonal'})
        self.assertEqual(attempts[0]['start_s'], 10.5)

    def test_both_configurations_failing_stops_at_the_pour(self):
        check = Mock(side_effect=PourConfigurationFailure('4', 'contact'))
        retry = Mock()
        attempts = []
        with self.assertRaises(PourConfigurationFailure):
            _preview_pour_candidates([(0, '4')], check, {'4': 'opposed'}, retry, attempts, 10.5,
                                     {'4': pour_configuration_order({})})
        retry.assert_called_once_with('4')
        self.assertEqual([a['configurations']['4'] for a in attempts], ['opposed', 'orthogonal'])
        self.assertEqual([a['start_s'] for a in attempts], [10.5, 10.5])

    def test_unrelated_error_does_not_retry_pour(self):
        retry = Mock()
        attempts = []
        check = Mock(side_effect=ValueError('grip lost'))
        with self.assertRaises(ValueError):
            _preview_pour_candidates([(0, '1')], check, {'4': 'opposed'}, retry, attempts, 1.,
                                     {'4': pour_configuration_order({})})
        retry.assert_not_called()
        self.assertEqual(attempts, [])

    def test_independent_commands_share_interval(self):
        group = [(0, 'box'), (1, 'apple')]
        self.assertEqual(list(_validated_groups(group, lambda batch: None)), [group])

    def test_conflict_yields_left_then_rechecks_right(self):
        checked = []
        def preview(group):
            checked.append(group)
            if len(group) == 2:
                raise Interference()
        left, right = (0, 'box'), (1, 'apple')
        schedule = _validated_groups([right, left], preview)
        self.assertEqual(next(schedule), [left])
        self.assertEqual(checked, [[right, left], [left]])
        self.assertEqual(next(schedule), [right])
        self.assertEqual(checked[-1], [right])

    def test_stationary_arm_can_block_left(self):
        def blocked(group):
            raise Interference()
        with self.assertRaises(Interference):
            next(_validated_groups([(0, 'box'), (1, 'apple')], blocked))

    def test_dependency_delays_left(self):
        commands = [dict(command_id='box', arm='arm1', depends_on=['apple']),
                    dict(command_id='apple', arm='arm2')]
        self.assertEqual(_timeline(commands), [['apple'], ['box']])
        commands[1]['depends_on'] = ['box']
        with self.assertRaises(ValueError):
            _timeline(commands)
