"""Static pair relations remain reusable across contact-policy changes."""
import numpy as np
from collision.planning_policy import _pair_topology, freeze_policy
from planning.tests.test_curobo_policy import scene


def test_topology_reused_for_dynamic_rules_and_invalidated_for_structure():
    with scene() as (runtime, checker, geom):
        first = _pair_topology(checker)
        checker.allow_gripper_environment_contact = True
        runtime.contact_target = 'target'
        runtime.gripper_controller.held_name = 'payload'
        runtime.data.qpos[0] += .1
        assert _pair_topology(checker) is first
        checker.excluded.add(frozenset((1, 2)))
        assert _pair_topology(checker) is not first


def test_cached_topology_matches_cold_policy_after_switch_and_restore():
    with scene() as (runtime, checker, geom):
        for held in (None, 'payload'):
            runtime.gripper_controller.held_name = held
            for allow in (False, True, False):
                checker.allow_gripper_environment_contact = allow
                cached, _ = freeze_policy(checker, runtime.get_joint_positions(), .003)
                checker.__dict__.pop('_frozen_pair_topology', None)
                cold, _ = freeze_policy(checker, runtime.get_joint_positions(), .003)
                for key in ('allowed_pairs', 'distance_overrides', 'base_distance_overrides'):
                    assert cached[key] == cold[key]
