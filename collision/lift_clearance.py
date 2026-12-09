"""Verify that an ordered lift trajectory leaves its initial clearance deficits."""
import mujoco
import numpy as np

from planning.common.errors import CollisionPlanningError
from planning.constraints.collision_sampling import collision_sampling_settings


def _samples(points, resolution):
    yield points[0]
    for start, end in zip(points, points[1:]):
        count = max(1, int(np.ceil(np.max(np.abs(end - start)) / resolution)))
        for i in range(1, count + 1):
            yield end if i == count else start + (end - start) * (i / count)


def validate_lift_path(checker, trajectory, request):
    """Check the execution samples in order, independently of planner query order."""
    from demo.interaction.carrying_safety import payload_pair_limit

    runtime = checker.backend
    model = runtime.model
    data = mujoco.MjData(model)
    margin = float(request['constraints']['safety_distance'])
    resolution, _ = collision_sampling_settings(request)
    proxy = getattr(checker, 'planning_proxy', None)
    measures = []
    initial = []
    limits = []
    labels = []
    source_pairs = set(checker._lift_clearance_pairs)
    if proxy is not None:
        proxy.prepare(request['constraints'], need_cpu_pairs=False)
        worlds = {group['id']: i for i, group in enumerate(proxy.world)}
        for key, bound in proxy.lift_bounds.items():
            a, b, limit = proxy._lift_base_limits[key]
            robot, world = (a, b) if b in worlds else (b, a)
            group = proxy.geometries[robot]
            box = worlds[world]
            for src in group['source_geoms']:
                for other in proxy.world[box]['source_geoms']:
                    source_pairs.add(frozenset((src, other)))
            # Even a permitted resting penetration may only recede during lift.
            limit = max(0., limit) if bound < 0. else limit
            if bound >= limit:
                continue
            indices = np.flatnonzero(proxy.sphere_geoms == robot)
            balls = proxy.spheres[indices]
            def sphere_gap(body=group['body'], balls=balls, box=box):
                centers = balls[:, :3] @ data.xmat[body].reshape(3, 3).T + data.xpos[body]
                return proxy._lift_box_gap(centers, balls[:, 3], box)
            measures.append(sphere_gap)
            initial.append(bound)
            limits.append(limit)
            labels.append(f"{group['body_name']} / {proxy.world[box]['body_name']} (proxy)")

    ignored = getattr(checker, '_lift_ignored_payload_geoms', ())
    payload = runtime.object_ids.get(runtime.gripper_controller.held_name)
    payload_bodies = {payload} if payload is not None else set()
    for body in range(1, model.nbody):
        if model.body_parentid[body] in payload_bodies:
            payload_bodies.add(body)
    for pair in source_pairs:
        a, b = sorted(pair)
        if a in ignored or b in ignored:
            continue
        if proxy is not None and not np.isfinite(proxy.source_limits[a, b]):
            continue
        ba, bb = model.geom_bodyid[[a, b]]
        support = ((ba in payload_bodies and b in checker.support_geoms)
                   or (bb in payload_bodies and a in checker.support_geoms))
        limit = payload_pair_limit(margin, getattr(checker, 'carrying_safety_distance', 0.),
                                   ba, bb, payload_bodies, checker.robot_bodies, support=support)
        start = checker._lift_clearance_pairs.get(pair, limit)
        if pair in checker._lift_clearance_pairs and start < 0.:
            limit = max(0., limit)
        measures.append(lambda a=a, b=b, limit=limit: mujoco.mj_geomDistance(
            model, data, a, b, max(.005, limit + .001), None))
        initial.append(start)
        limits.append(limit)
        labels.append(f'{checker.geom_names[a]} / {checker.geom_names[b]} (source)')

    if not measures:
        return
    limits = np.asarray(limits)
    peak = np.minimum(initial, limits)
    points = np.asarray(trajectory.get('time_parameterized_waypoints', trajectory['waypoints']))
    for sample, joints in enumerate(_samples(points, resolution)):
        checker._position_probe(data, joints)
        gaps = np.array([measure() for measure in measures])
        # A fixed tolerance against the high-water mark prevents cumulative drift.
        lower = np.where(peak >= 0., np.maximum(0., peak - 1.e-6), peak - 1.e-6)
        hits = np.flatnonzero(gaps < lower - 1.e-9)
        if len(hits):
            i = hits[0]
            raise CollisionPlanningError(
                f'Lift clearance decreased for {labels[i]} at sample {sample}: '
                f'{gaps[i] * 1000:.3f} mm below required {lower[i] * 1000:.3f} mm')
        peak = np.minimum(limits, np.maximum(peak, gaps))
