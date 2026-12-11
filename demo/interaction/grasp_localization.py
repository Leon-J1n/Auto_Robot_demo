"""Check visual grasp points against the live RGB-D target before planning."""
from dataclasses import replace

import mujoco
import numpy as np

from skills.atomic_action.perception.vlm_estimate.depth import InvalidPointDepth
from demo.interaction.object_library import GraspResolutionError

MAX_PERCEPTION_ATTEMPTS = 3


def localization_error(reason, attempts):
    error = GraspResolutionError(reason)
    error.details = dict(error_code='GRASP_LOCALIZATION_FAILED', failed_stage='perception',
                         error_message=reason, attempts=list(attempts))
    return error


def target_mask(backend, frame, name, target, *, handle, closing, labels=None):
    """Use the moving body and current handle transform, including opened links."""
    root = backend.object_ids[name + '__' + target['link'] if target.get('link') else name]
    model, data = backend.model, backend.data
    bodies = {int(root)}
    for body in range(root + 1, model.nbody):
        if model.body_parentid[body] in bodies:
            bodies.add(body)
    if labels is None:
        labels = backend.camera_body_labels(frame)
    mask = np.isin(labels, list(bodies)) & np.isfinite(frame.depth) & (frame.depth > 0)
    if not handle:
        return mask
    bars = [g for g, body in enumerate(model.geom_bodyid) if body in bodies and
            'graspable_handle_bar_' in (model.geom(g).name or '')]
    if not bars:
        raise localization_error('目标部件没有可核对的把手几何', [])
    if closing and not target.get('link') and len({int(model.geom_bodyid[g]) for g in bars}) > 1:
        opened = set()
        for j, body in enumerate(model.jnt_bodyid):
            if body not in bodies or model.jnt_type[j] != mujoco.mjtJoint.mjJNT_SLIDE or not model.jnt_limited[j]:
                continue
            closed = min(model.jnt_range[j], key=abs)
            if abs(closed) <= .001 and abs(data.qpos[model.jnt_qposadr[j]] - closed) > .005:
                opened.add(int(body))
        if len(opened) != 1:
            raise localization_error('无法唯一确定要关闭的活动层，请指定目标把手', [])
        bars = [g for g in bars if model.geom_bodyid[g] in opened]
    ys, xs = np.nonzero(mask)
    z = frame.depth[ys, xs]
    intr = frame.intrinsics
    camera = np.column_stack(((xs-intr.cx)*z/intr.fx, -(ys-intr.cy)*z/intr.fy, -z))
    world = camera @ frame.camera_pose.rotation_matrix.T + frame.camera_pose.position
    inside = np.zeros(len(xs), dtype=bool)
    for g in bars:
        center, extent = model.geom_aabb[g].reshape(2, 3)
        local = (world-data.geom_xpos[g]) @ data.geom_xmat[g].reshape(3, 3)
        # Five millimetres allows for visual/collision surface registration.
        inside |= ((labels[ys, xs] == model.geom_bodyid[g]) &
                   (np.linalg.norm(np.maximum(abs(local-center)-extent, 0.), axis=1) <= .005))
    mask[ys, xs] = inside
    return mask


def _crop(frame, mask, padding):
    ys, xs = np.nonzero(mask)
    left, top = max(0, int(xs.min())-padding), max(0, int(ys.min())-padding)
    right = min(mask.shape[1], int(xs.max())+1+padding)
    bottom = min(mask.shape[0], int(ys.max())+1+padding)
    k = frame.intrinsics
    return replace(frame, rgb=frame.rgb[top:bottom,left:right], depth=frame.depth[top:bottom,left:right],
                   intrinsics=replace(k, width=right-left, height=bottom-top, cx=k.cx-left, cy=k.cy-top)), (left, top)


def locate(resolver, name, target, *, target_id, handle, camera_id, wrist=False):
    key = resolver.operation_id or str(target_id)
    attempts = resolver.grasp_attempts.setdefault(key, [])
    reason = attempts[-1].get('reason', '') if attempts else ''
    valid_point_without_axis = None
    while len(attempts) < MAX_PERCEPTION_ATTEMPTS:
        frame = resolver.backend.get_camera_frame(camera_id)
        def mask_for(view):
            return target_mask(resolver.backend, view, name, target, handle=handle,
                               closing=key in resolver.closing_grasps)
        mask = mask_for(frame)
        if (not mask.any() or len(attempts) == 2) and not wrist:
            other = 'wrist' if camera_id in {'global', 'global_camera'} else 'global'
            try:
                alternative = resolver.backend.get_camera_frame(other)
            except (KeyError, ValueError):
                alternative = None
            if alternative is not None:
                other_mask = mask_for(alternative)
                if other_mask.any() and (not mask.any() or other_mask.sum() >= mask.sum()):
                    frame, mask = alternative, other_mask
        if not mask.any():
            if valid_point_without_axis is not None:
                break
            error = localization_error('当前相机中未找到目标把手的可验证深度' if handle else
                                       '当前相机中未找到目标物体的可验证深度', attempts)
            error.details['target_visible'] = False
            raise error
        # Preserve context on the first handle observation, then narrow the view.
        origin = None
        view = frame
        if attempts or not handle:
            view, origin = _crop(frame, mask, 8 if len(attempts) == 2 else 28)
        instruction = '请选目标把手横杆可见表面上的抓取点。' if handle else '请选目标物体可见表面上的抓取点。'
        if wrist:
            instruction += '这是腕部精定位，只修正位置，返回 is_elongated=false。'
        if reason:
            instruction += '上次定位被拒绝：' + reason + '。请重新观察，避开背景、桌面和轮廓边缘。'
        record = dict(attempt=len(attempts)+1, camera=frame.camera_id, sequence=frame.sequence,
                      crop_origin=origin, image_size=[view.intrinsics.width, view.intrinsics.height])
        attempts.append(record)
        try:
            estimate = resolver.estimator.estimate_frame(view, point_type='vertical' if handle else 'grasp',
                        target=target.get('target_description', name), instruction=instruction, allow_axis_retry=False)
        except InvalidPointDepth as exc:
            reason = '抓取点没有有效深度'
            record.update(reason=reason, depth_error=exc.details)
            continue
        except ValueError as exc:
            details = getattr(exc, 'details', {})
            if details.get('error_code') != 'VLM_RESPONSE_FAILED':
                raise
            reason = '视觉回答没有可用的规范化选点'
            record.update(reason=reason, response_error=details.get('error_message'))
            continue
        estimate = resolver._restore_crop_pixel(estimate, origin)
        x, y = (estimate['pixel'][k] for k in 'xy')
        record.update(pixel=estimate['pixel'], depth_m=estimate['depth_m'], world_point=estimate['world_point'])
        confidence = estimate.get('confidence')
        if (wrist and confidence is None) or (confidence is not None and not .5 <= confidence <= 1.):
            reason = '模型未能可靠识别目标'
        elif not np.isfinite(list(estimate['world_point'].values())).all() or not mask[y, x]:
            reason = '选点不属于指定把手表面或深度无效' if handle else '选点不属于目标物体表面或深度无效'
        elif (not wrist and estimate.get('axis_status') == 'invalid' and not estimate.get('axis_depth_failure')
              and len(attempts) < MAX_PERCEPTION_ATTEMPTS):
            valid_point_without_axis = estimate, frame, record
            reason = '长轴参考点无效，请在同一物体表面重新定位长轴'
        else:
            record['accepted'] = True
            estimate['localization_attempts'] = [dict(a) for a in attempts]
            return estimate, frame
        record['reason'] = reason
    if valid_point_without_axis is not None:
        estimate, frame, record = valid_point_without_axis
        record.update(accepted=True, axis_fallback=True)
        estimate['localization_attempts'] = [dict(a) for a in attempts]
        return estimate, frame
    raise localization_error(f'未能定位{name}的' + ('把手' if handle else '抓取点') +
                             f'（已使用 {len(attempts)} 次感知）' + ('：' + reason if reason else ''), attempts)
