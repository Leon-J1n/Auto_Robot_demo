"""Batch observe visible operation targets before motion, then validate on use."""
from copy import deepcopy

import numpy as np

from demo.interaction.object_library import GraspResolutionError, model_id_for, scene_object_by_id, uses_aabb_side_grasp
from demo.interaction.relative_placement import placement_parameters, region_points, validate_relative_point
from demo.interaction.visual_targets import infer_operation_ids
from demo.interaction.vlm_grasp import aabb_placement_estimate


def _hint(frame, world):
    x, y, z = (world - frame.camera_pose.position) @ frame.camera_pose.rotation_matrix
    k = frame.intrinsics
    if z >= 0:
        return None
    uv = [(k.cx - k.fx*x/z)/(k.width-1), (k.cy + k.fy*y/z)/(k.height-1)]
    return uv if all(0 <= value <= 1 for value in uv) else None


def prepare(resolver, commands, resources):
    from demo.interaction.grasp_localization import _crop, target_mask
    board, backend = resolver.blackboard, resolver.backend
    resolver.operation_ids = infer_operation_ids(commands)
    state = backend.get_state()
    board.observe(state)
    frame = backend.get_camera_frame('global')
    labels = backend.camera_body_labels(frame)
    operations, contexts, deferred = [], {}, {}
    masks = {}
    for command in commands:
        skill = command['skill_name']
        if skill not in ('pick', 'put'):
            continue
        params = command['parameters']
        key = str(command['command_id'])
        if key in getattr(resolver, 'handle_links', {}):
            continue
        kind = 'grasp' if skill == 'pick' else 'place'
        obj = scene_object_by_id(resources.scene, params['target'])
        name = obj['object_name_in_scene']
        resolver.set_command_context(key)
        target = resolver._visual_target(params['target'], kind)
        if target is None:
            continue
        if kind == 'grasp' and uses_aabb_side_grasp(obj):
            continue
        if kind == 'grasp' and resolver.is_visual_handle(params['target'], resources):
            continue  # Handle localization requires an explicit model link.
        if target.get('camera_id', 'global') != 'global':
            continue
        anchor = name + '__' + target['link'] if target.get('link') else name
        relation = placement_parameters(params) if kind == 'place' else {'relation': 'at'}
        if relation['relation'] in ('above', 'below'):
            continue  # Already determined geometrically at execution.
        pose = board.require_pose(name)
        region = None
        body = backend.object_ids[anchor]
        center = board.require_pose(anchor)['position']
        if relation['relation'] != 'at':
            metadata = board.model(resolver.client, model_id_for(obj))
            try:
                region = resolver.support_region(name, relation, pose, metadata, resources)
            except GraspResolutionError as exc:
                deferred[key] = str(exc)
                continue
            body = region['support_body_id']
            center = region['region_center_world']
        hint = _hint(frame, np.asarray(center))
        if kind == 'grasp':
            try:
                mask = target_mask(backend, frame, name, target, handle=False, closing=key in resolver.closing_grasps,
                                   labels=labels)
            except GraspResolutionError as exc:
                deferred[key] = str(exc)
                continue
        else:
            mask = (labels == body) & np.isfinite(frame.depth) & (frame.depth > 0)
            if region:
                _, pixels = region_points(frame, region)
                region_mask = np.zeros_like(mask)
                if len(pixels):
                    region_mask[tuple(pixels.T)] = True
                mask &= region_mask
        if not mask.any():
            deferred[key] = '目标表面在起始帧中没有可见有效深度'
            continue
        masks[key] = mask
        if kind == 'grasp':
            # A tall object's authored origin can be on the table. Project the
            # centre of its visible upper surface for the overhead VLM hint.
            ys, xs = np.nonzero(mask)
            depths = frame.depth[ys, xs]
            intr = frame.intrinsics
            camera_points = np.column_stack(((xs-intr.cx)*depths/intr.fx,
                                             -(ys-intr.cy)*depths/intr.fy, -depths))
            heights = camera_points @ frame.camera_pose.rotation_matrix[2]
            top = heights >= np.percentile(heights, 85)
            hint = [np.median(xs[top]) / (mask.shape[1]-1), np.median(ys[top]) / (mask.shape[0]-1)]
        if hint is None:
            ys, xs = np.nonzero(mask)
            hint = [float(xs.mean() / (mask.shape[1]-1)), float(ys.mean() / (mask.shape[0]-1))]
        operations.append(dict(command_id=key, point_type=kind, target=target.get('target_description', anchor),
                               hint_xy=hint, **relation))
        contexts[key] = (name, anchor, body, region, obj)
    errors = {}
    try:
        estimates = resolver.estimator.estimate_operations(frame, operations) if operations else {}
    except ValueError as exc:
        errors['batch'] = str(exc)
        estimates = {}
    missing = {}
    accepted = {}
    for op in operations:
        key = op['command_id']
        name, anchor, body, region, obj = contexts[key]
        mask = masks[key]
        grasp = op['point_type'] == 'grasp'
        attempts = resolver.grasp_attempts.setdefault(key, []) if grasp else []
        for attempt in range(1, 4):
            record = dict(attempt=attempt, camera=frame.camera_id, sequence=frame.sequence,
                          source='global_perception')
            attempts.append(record)
            try:
                if attempt == 1:
                    estimate = estimates.get(key)
                else:
                    view, origin = _crop(frame, mask, 28 if attempt == 2 else 8)
                    left, top = origin
                    ys, xs = np.nonzero(mask)
                    hint = [(xs.mean()-left)/max(view.intrinsics.width-1, 1),
                            (ys.mean()-top)/max(view.intrinsics.height-1, 1)]
                    record.update(crop_origin=origin, image_size=[view.intrinsics.width, view.intrinsics.height])
                    result = resolver.estimator.estimate_operations(view, [{**op, 'hint_xy': hint}])
                    estimate = result.get(key)
                    if estimate is not None:
                        estimate = resolver._restore_crop_pixel(estimate, origin)
                if estimate is None:
                    raise ValueError('未返回有效候选点')
                u, v = (estimate['pixel'][axis] for axis in 'xy')
                record.update(pixel=estimate['pixel'], world_point=estimate['world_point'], depth_m=estimate['depth_m'])
                if not mask[v, u] or (estimate.get('confidence') is not None and estimate['confidence'] < .5):
                    raise ValueError('候选点未通过目标表面或置信度校验')
                if region:
                    validate_relative_point(estimate, region)
            except (ValueError, GraspResolutionError) as exc:
                record['reason'] = str(exc)
                continue
            record['accepted'] = True
            if grasp:
                body = int(labels[v, u])
                visible_name = backend.model.body(body).name
                if visible_name in board.objects:
                    anchor = visible_name
                estimate['localization_attempts'] = deepcopy(attempts)
            break
        else:
            if grasp or op['relation'] != 'at' or anchor != name:
                missing[key] = dict(target=name, attempts=attempts)
                continue
            try:
                estimate = aabb_placement_estimate(board.model(resolver.client, model_id_for(obj)),
                                                   obj, board.require_pose(name))
            except (ValueError, GraspResolutionError) as exc:
                missing[key] = dict(target=name, attempts=attempts, fallback_error=str(exc))
                continue
        accepted[key] = dict(target=name, point_type=op['point_type'], attempts=deepcopy(attempts),
                             estimate=deepcopy(estimate))
        board.operation_candidates[key] = dict(estimate=estimate, target=name, anchor=anchor,
                                               support_body_id=int(body), status='available')
    resolver.observed_objects = deepcopy(board.objects)
    return dict(status='failed' if missing else 'ready', requested=len(operations),
                accepted=len(accepted), candidates=accepted, deferred=deferred, missing=missing, errors=errors)


def current_candidate(resolver, state):
    entry = resolver.blackboard.operation_candidates.get(resolver.operation_id)
    if not entry or entry['status'] != 'available':
        return None
    backend = resolver.backend
    point = np.array([entry['estimate']['world_point'][a] for a in 'xyz'])
    held = (state.get('gripper') or {}).get('object_id')
    for name, old in resolver.observed_objects.items():
        new = state.get('objects', {}).get(name)
        if new is None:
            entry['status'] = 'scene_changed'
            return None
        delta = np.linalg.norm(np.subtract(new['position'], old['position']))
        alignment = abs(np.dot(new['quaternion_xyzw'], old['quaternion_xyzw']))
        if delta <= .003 and alignment >= np.cos(np.deg2rad(1)):
            continue
        body = backend.object_ids[name]
        dependency = name in (entry['anchor'], entry['target']) or body == entry['support_body_id']
        if not dependency:
            if name == held:
                continue
            geoms = np.flatnonzero(backend.model.geom_bodyid == body)
            near = any(np.linalg.norm(backend.data.geom_xpos[g] - point)
                       <= backend.model.geom_rbound[g] + .05 for g in geoms)
            if not near:
                continue
        entry['status'] = 'scene_changed'
        return None
    entry['status'] = 'used'
    return deepcopy(entry['estimate'])
