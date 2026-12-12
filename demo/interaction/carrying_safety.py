"""Apply a planning margin while a payload is retained by the gripper."""


import math
from copy import deepcopy
from contextlib import contextmanager

# Match the ordinary 3 mm planning clearance while a payload is attached.
# Negative values remain available only when explicitly requested for a
# reviewed asset-specific case.
DEFAULT_CARRYING_SAFETY_DISTANCE = 0.003


PUT_PAYLOAD_LIMIT_M = -.003


@contextmanager
def put_payload_contacts(checker, target_id):
    """Allow shallow payload contact with the named scene object's own geometry."""
    from collision.planning_policy import contact_bodies
    previous = getattr(checker, 'put_target_bodies', frozenset())
    checker.put_target_bodies = frozenset(contact_bodies(
        checker, None, target_id, exclude_other_objects=True))
    try:
        yield
    finally:
        checker.put_target_bodies = previous


def split_carrying_safety(request):
    """Consume the demo planning option without extending the grasp skill API."""
    result = deepcopy(request)
    value = result.get('strategy_params', {}).pop('safety_distance', DEFAULT_CARRYING_SAFETY_DISTANCE)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('grasp_request.strategy_params.safety_distance must be a finite number in metres')
    return result, float(value)


def payload_safety_distance(requested, held_name, carrying_distance=DEFAULT_CARRYING_SAFETY_DISTANCE):
    """Positive-margin planning applies signed payload/environment clearance.

    Zero-margin execution checks retain their actual-contact semantics.
    """
    requested = float(requested)
    if held_name and requested > 0:
        return float(carrying_distance) if carrying_distance < 0 else max(requested, carrying_distance)
    return requested


def payload_pair_limit(requested, carrying_distance, first, second, payload_bodies, robot_bodies, *,
                       support=False, put_target_bodies=()):
    """Apply carrying clearance only between the payload and external world."""
    limit = -.001 if support else float(requested)
    external = ((first in payload_bodies and second not in payload_bodies and second not in robot_bodies)
                or (second in payload_bodies and first not in payload_bodies and first not in robot_bodies))
    if external:
        other = second if first in payload_bodies else first
        if other in put_target_bodies:
            return PUT_PAYLOAD_LIMIT_M
    if external and requested > 0:
        payload_limit = payload_safety_distance(requested, True, carrying_distance)
        return min(limit, payload_limit) if support else payload_limit
    return limit
