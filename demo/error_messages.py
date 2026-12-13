"""Short error explanations that retain the cause and measured evidence."""
import math
from collections import Counter
from numbers import Real


_CAUSES = {
    'VLM grasp depth is outside the target model bounds': 'VLM 抓取点深度超出目标模型范围',
    'VLM grasp depth is on the hidden side; selected depth may belong to the table/background':
        'VLM 抓取点落在目标背面，疑似选到了桌面或背景深度',
    'VLM placement point is outside the target model bounds': 'VLM 放置点超出目标模型范围',
    'VLM placement point is too close to the target rim': 'VLM 放置点太靠近容器边缘',
    'VLM placement point is on the target wall or rim': 'VLM 放置点落在容器侧壁或边缘',
    'No visible basket floor depth inside the target model': '目标内部没有可见底面的有效深度',
    'Target is behind the requested camera': '目标位于所选相机后方',
    'Target projects outside the requested camera image': '目标超出所选相机视野',
    'RGB-D surface point is outside the model grasp depth': 'RGB-D 表面点没有可用的抓取深度',
    'VLM placement requires a confirmed held object': '尚未确认抓住物体，无法计算放置位姿',
    'RobotModelRef.grasp_frame calibration is required': '缺少机械臂抓取坐标系标定',
    'No collision-free IK solution exists for the relative move_to target': '相对移动目标没有无碰撞的逆解',
    'VLM response must start with a JSON object.': 'VLM 返回内容不是有效的 JSON 对象',
    'VLM response must be a JSON object.': 'VLM 返回内容不是 JSON 对象',
    'No IK configuration reaches the target.': '目标位姿没有可用逆解',
    'Start state is in collision.': '运动起点存在碰撞或安全间距不足',
    'Goal state is in collision.': '运动终点存在碰撞或安全间距不足',
    'Grasp lost: sustained contact loss or measured payload slip.': '持物持续丢失接触，或检测到物体相对夹爪滑移',
    'Grasp failed: the payload lost stable contact.': '持物失去稳定接触',
}
_REASONS = {
    'prepoint_ik': '预接近位姿无逆解', 'prepoint_collision': '预接近位姿间距不足或碰撞',
    'contact_ik': '接触路径无逆解', 'contact_collision': '接触路径间距不足或碰撞',
    'contact_planning': '接触路径规划失败', 'ik_failed': '目标位姿无逆解',
    'goal_collision': '目标位姿间距不足或碰撞',
    'grasp_confirmation_failed': '夹爪闭合后未确认抓住目标',
    'grasp_closure_collision': '夹爪闭合或张开时发生碰撞',
    'grasp_closure_failed': '夹爪闭合预检失败',
    'grasp_below_table_floor': '闭爪前张开夹爪最低点未高于桌面底限',
    'grasp_geometry_collision': '抓取位姿下夹爪静态张开构型与环境碰撞或安全间距不足',
}


def _number(value):
    return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)


def user_error(error, *, target_name=None, fallback='操作未能完成，请检查场景和操作指令。', stage=None):
    """One actionable console message; raw evidence stays in the report."""
    error = error if isinstance(error, dict) else {}
    code = str(error.get('error_code') or '').upper()
    details = error.get('details') if isinstance(error.get('details'), dict) else {}
    evidence = error.get('evidence') or details.get('evidence') or {}
    evidence = evidence if isinstance(evidence, dict) else {}
    target = target_name if target_name not in (None, 'None', '') else '目标物体'
    target = error.get('target_name') or details.get('target_name') or target
    if code == 'MODULE_NOT_FOUND' and error.get('missing_module'):
        return '运行环境', f"无法导入 Python 模块 {error['missing_module']}，请检查项目文件和 Python 环境。"
    if stage == 'pts_estimate_initialization':
        return '点云位姿估计', '预测器初始化失败，请检查 pts_estimate/predictor.py 中的 create_predictor() 和任务报告。'
    if code == 'PTS_ESTIMATE_FAILED':
        return '点云位姿估计', f'未取得 {target} 的可用候选位姿，请检查任务报告中的 pts_estimates。'
    if code == 'PAYLOAD_NOT_FOUND':
        return '抓取物丢失', f'恢复次数已用完，重新感知时未找到 {target}。'
    if code == 'EXECUTION_TIMEOUT' and details.get('stroke_contact_lost'):
        return '机械臂运动', '推拉运动执行超时，夹爪已失去稳定接触。'
    if code == 'PAYLOAD_REGRASP_FAILED':
        return '抓取失败', f'恢复次数已用完，未能重新稳定抓持 {target}。'
    if code == 'GRIPPER_OPENING_TIMEOUT' or (
            not code and error.get('error_message') == 'Gripper opening timed out'):
        return '夹爪操作', '夹爪张开超时，请检查夹爪是否受阻或设备状态。'
    if code == 'GRASP_LOCALIZATION_FAILED':
        return '抓取定位', error.get('error_message') or f'无法确认 {target} 的抓取点。'
    if code == 'GRASP_POSE_INFEASIBLE':
        return '目标位置', '目标抓取位姿不可行。'
    if code == 'PLACEMENT_REGION_UNOBSERVED':
        return '区域不可见', f'无法观察到 {target} 的指定放置区域，请调整视角或移开遮挡物。'
    if code in {'GRASP_FAILED', 'GRASP_NOT_CONFIRMED', 'CONTACT_LOST'}:
        lost = (code == 'CONTACT_LOST' or evidence.get('contact_lost')
                or error.get('contact_loss_duration_s') is not None
                or error.get('failed_stage') == 'post_command_verification')
        if lost:
            held = evidence.get('object_id') or target
            return '夹爪操作', f'夹爪与 {held} 失去接触，请检查物体是否移动或掉落。'
        return '抓取未成功', f'夹爪未能稳定抓住 {target}，请检查抓取位置或物体状态。'
    if code in {'JOINT_LIMIT', 'ROBOT_JOINT_LIMIT', 'JOINT_LIMIT_VIOLATION'}:
        joints = details.get('joints') or [details]
        for item in joints:
            if not isinstance(item, dict):
                continue
            joint = item.get('joint') or item.get('joint_name')
            lower, upper = item.get('lower'), item.get('upper')
            if joint and _number(lower) and _number(upper):
                return '机械臂运动', f'机械臂的关节 {joint} 超出活动范围 [{lower:g}, {upper:g}] rad。'
        return '机械臂运动', '机械臂关节超出活动范围，请调整目标位置或方向。'
    if code in {'TARGET_POSE_COLLISION', 'PREPOINT_COLLISION', 'CLEARANCE_INSUFFICIENT'}:
        return '目标位置', '目标位置与周围环境冲突，无法到达。'
    if code in {'NO_VALID_TARGET_POSE', 'NO_VALID_CANDIDATE', 'PLACEMENT_HEIGHT_SEARCH_FAILED',
                'TARGET_RESOLUTION_FAILED', 'GRASP_DEPTH_SEARCH_FAILED', 'GRASP_PRECHECK_FAILED',
                'GRASP_CLOSURE_INFEASIBLE', 'NO_VALID_APPROACH'}:
        return '目标位置', '未能找到可用的目标位置，请检查场景和操作指令。'
    if code in {'IK_FAILED', 'TARGET_UNREACHABLE', 'TARGET_POSE_UNREACHABLE',
                'PREPOINT_UNREACHABLE', 'CONTACT_PATH_UNREACHABLE', 'SINGULARITY_RISK',
                'PATH_CONSTRAINT_INFEASIBLE'}:
        if code == 'PATH_CONSTRAINT_INFEASIBLE' and list(_contacts(error)):
            return '机械臂运动', '目标路径受阻，机械臂无法安全移动。'
        return '机械臂运动', '无法规划出合适的机械臂姿态，请调整目标位置或方向。'
    if code == 'PLANNING_TIMEOUT':
        return '机械臂运动', '规划超时，在时限内未找到可执行的轨迹。'
    if code in {'COLLISION_DETECTED', 'PATH_NOT_FOUND', 'PLANNING_FAILED',
                'CONTACT_PATH_COLLISION', 'CONTACT_PATH_PLANNING_FAILED', 'JOINT_CONFIGURATION_SEARCH_FAILED'}:
        return '机械臂运动', '目标路径受阻，机械臂无法安全移动。'
    if code in {'EXECUTION_FAILED', 'EXECUTION_TIMEOUT', 'ACTUATOR_TRACKING_FAILED',
                'TARGET_NOT_REACHED', 'POSE_VERIFICATION_FAILED', 'TRAJECTORY_INVALID'}:
        return '机械臂运动', '机械臂未能到达目标位置，请重试或检查设备状态。'
    category = error_category(error, stage=stage)
    if category in {'观测与感知', 'VLM 交互'}:
        return '目标识别', f'未能识别目标物体 {target}，请确认物体在视野内且清晰可见。'
    if code == 'RELEASE_FAILED':
        return '夹爪操作', f'夹爪未能释放 {target}，请检查夹爪和物体状态。'
    if code in {'GRASP_CLOSURE_COLLISION', 'GRASP_OPENING_COLLISION'}:
        return '夹爪操作', '夹爪操作与周围环境冲突，请检查抓取位置。'
    return category, fallback


def error_from_exception(exc, *, stage=None, existing=None):
    """Retain both structured diagnostics and the original exception cause."""
    payload = getattr(exc, 'details', None)
    result = {}
    if isinstance(payload, dict):
        if any(key in payload for key in ('error_code', 'error_message', 'failed_stage')):
            result.update(payload)
        else:
            result['details'] = payload
    elif payload is not None:
        result['details'] = payload
    code = getattr(exc, 'error_code', None) or getattr(exc, 'code', None)
    if code:
        result.setdefault('error_code', getattr(code, 'value', code))
    if isinstance(existing, dict):
        result.update(existing)
    if isinstance(exc, ModuleNotFoundError) and exc.name:
        result.setdefault('error_code', 'MODULE_NOT_FOUND')
        result['missing_module'] = exc.name
    if not result.get('error_message'):
        result['error_message'] = str(exc) or type(exc).__name__
    result.setdefault('failed_stage', stage)
    return result


# Rejections and attempts are diagnostic history, never the current event.
def _contacts(error):
    if isinstance(error, dict):
        if ((error.get('geom1') and error.get('geom2')) or
                (error.get('body1') and error.get('body2'))):
            yield error
        direct = list(_contacts(error.get('contacts')))
        if direct:
            yield from direct
            return
        details = list(_contacts(error.get('details')))
        if details:
            yield from details
            return
        yield from _contacts(error.get('error'))
    elif isinstance(error, (list, tuple)):
        for item in error:
            yield from _contacts(item)


_SEARCH_FAILURES = {
    'GRASP_DEPTH_SEARCH_FAILED': '抓深候选全部不可行',
    'PLACEMENT_HEIGHT_SEARCH_FAILED': '未找到可用放置位姿',
    'NO_VALID_APPROACH': '预接近候选全部不可行',
    'NO_VALID_TARGET_POSE': '目标位姿候选全部不可用',
    'TARGET_POSE_COLLISION': '目标位姿候选全部被碰撞或间距检查淘汰',
    'TARGET_POSE_UNREACHABLE': '目标位姿候选均无可用逆解',
    'GRASP_CLOSURE_INFEASIBLE': '抓取候选几何或接触路径检查全部失败',
    'GRASP_PRECHECK_FAILED': '抓取候选几何或接触路径检查全部失败',
    'JOINT_CONFIGURATION_SEARCH_FAILED': '关节构型搜索未找到可用路径',
    'PREPOINT_UNREACHABLE': '预接近候选均无可用逆解',
    'PREPOINT_COLLISION': '预接近候选均被碰撞或间距检查淘汰',
    'CONTACT_PATH_UNREACHABLE': '接触路径候选均无可用逆解',
    'CONTACT_PATH_COLLISION': '接触路径候选均被碰撞或间距检查淘汰',
    'CONTACT_PATH_PLANNING_FAILED': '接触路径候选规划均失败',
}
_REASONS.update({
    'COLLISION_DETECTED': '碰撞或安全间距检查失败',
    'PATH_CONSTRAINT_INFEASIBLE': '指定路径约束检查失败',
    'PLANNING_TIMEOUT': '规划超时', 'PATH_NOT_FOUND': '规划预算内未找到路径',
    'PLANNING_FAILED': '路径规划失败', 'IK_FAILED': '逆运动学求解失败',
    'JOINT_LIMIT_VIOLATION': '超出关节限位',
    'contact_validation_failed': '接触路径预检失败',
    'unknown': '未提供具体原因',
})

_ERROR_CATEGORY_BY_CODE = {
    # Request and precondition checks.
    'INVALID_REQUEST': '请求与状态检查', 'UNKNOWN_STRATEGY': '请求与状态检查',
    'NOT_IMPLEMENTED': '请求与状态检查', 'SCENE_CHANGED': '请求与状态检查',
    'CONTROLLER_NOT_READY': '请求与状态检查', 'PUT_TARGET_IS_HELD_OBJECT': '请求与状态检查',
    'OBJECT_NOT_HELD': '请求与状态检查', 'RETREAT_REFERENCE_MISSING': '请求与状态检查',
    # Observation and perception.
    'TARGET_NOT_FOUND': '观测与感知', 'TARGET_DESCRIPTION_AMBIGUOUS': '观测与感知',
    'MODEL_NOT_FOUND': '观测与感知', 'INSTANCE_AMBIGUOUS': '观测与感知',
    'SENSOR_DATA_UNAVAILABLE': '观测与感知', 'DEPTH_UNAVAILABLE': '观测与感知',
    'INSUFFICIENT_POINTS': '观测与感知', 'PROJECTION_FAILED': '观测与感知',
    'ORIENTATION_ESTIMATION_FAILED': '观测与感知', 'POSE_ESTIMATION_FAILED': '观测与感知',
    'GRASP_POSE_PREDICTION_FAILED': '观测与感知', 'LOW_CONFIDENCE': '观测与感知',
    'GRASP_LOCALIZATION_FAILED': '观测与感知', 'LOCALIZATION_TIMEOUT': '观测与感知', 'VLM_DEPTH_INVALID': '观测与感知',
    'HANDLE_POSE_ESTIMATION_FAILED': '观测与感知', 'PLACEMENT_PERCEPTION_FAILED': '观测与感知',
    'AABB_FACE_AMBIGUOUS': '观测与感知',
    # Target parsing and pose construction.
    'TARGET_RESOLUTION_FAILED': '目标解析', 'FRAME_TRANSFORM_FAILED': '目标解析',
    'REFERENCE_INVALID': '目标解析', 'DIRECTION_UNRESOLVED': '目标解析',
    'SEMANTIC_DIRECTION_AMBIGUOUS': '目标解析', 'INVALID_OFFSET': '目标解析',
    'NO_VALID_CANDIDATE': '目标解析',
    'WRIST_GRASP_REFINEMENT_FAILED': '目标解析', 'PLACEMENT_REGION_UNOBSERVED': '目标解析',
    # Target pose feasibility.
    'GRASP_POSE_INFEASIBLE': '目标可行性',
    'TARGET_UNREACHABLE': '目标可行性', 'TARGET_POSE_UNREACHABLE': '目标可行性',
    'TARGET_POSE_COLLISION': '目标可行性', 'NO_VALID_TARGET_POSE': '目标可行性',
    'GRASP_DEPTH_SEARCH_FAILED': '目标可行性', 'PLACEMENT_HEIGHT_SEARCH_FAILED': '目标可行性',
    'IK_FAILED': '目标可行性',
    'JOINT_LIMIT_VIOLATION': '目标可行性', 'SINGULARITY_RISK': '目标可行性',
    'CLEARANCE_INSUFFICIENT': '目标可行性', 'GRASP_CLOSURE_INFEASIBLE': '目标可行性',
    'GRASP_CLOSURE_COLLISION': '目标可行性', 'GRASP_OPENING_COLLISION': '目标可行性',
    'GRASP_PRECHECK_FAILED': '目标可行性', 'PREPOINT_UNREACHABLE': '目标可行性',
    'PREPOINT_COLLISION': '目标可行性', 'CONTACT_PATH_UNREACHABLE': '目标可行性',
    'CONTACT_PATH_COLLISION': '目标可行性', 'NO_VALID_APPROACH': '目标可行性',
    # Path search and trajectory construction.
    'PATH_CONSTRAINT_INFEASIBLE': '路径规划', 'PLANNING_FAILED': '路径规划',
    'PATH_NOT_FOUND': '路径规划', 'PLANNING_TIMEOUT': '路径规划',
    'TRAJECTORY_INVALID': '路径规划', 'CONTACT_PATH_PLANNING_FAILED': '路径规划',
    'JOINT_CONFIGURATION_SEARCH_FAILED': '路径规划',
    # Motion execution and safety stops.
    'EXECUTION_FAILED': '运动执行', 'EXECUTION_TIMEOUT': '运动执行',
    'STOPPED_BY_SAFETY': '运动执行', 'ACTUATOR_TRACKING_FAILED': '运动执行',
    'PUSH_PULL_TIMEOUT': '运动执行', 'PUSH_PULL_EXECUTION_ERROR': '运动执行',
    'CONTACT_NOT_ESTABLISHED': '运动执行', 'CONTACT_LOST': '运动执行',
    'FORCE_LIMIT': '运动执行', 'ROBOT_JOINT_LIMIT': '运动执行',
    'JOINT_LIMIT': '运动执行', 'TRAVEL_LIMIT': '运动执行',
    'COLLISION_DETECTED': '路径规划', 'TARGET_NOT_REACHED': '运动执行',
    'DOOR_TARGET_NOT_REACHED': '运动执行', 'DRAWER_TARGET_NOT_REACHED': '运动执行',
    # Post-action outcome checks.
    'GRASP_FAILED': '结果验证', 'GRASP_NOT_CONFIRMED': '结果验证',
    'POSE_VERIFICATION_FAILED': '结果验证', 'RELEASE_FAILED': '结果验证',
    'POUR_OUTLET_DRIFT': '结果验证', 'POUR_OPENING_NOT_DOWN': '结果验证',
}

_ERROR_CATEGORY_BY_STAGE = {
    'validation': '请求与状态检查', 'state_sync': '请求与状态检查',
    'conversion': '请求与状态检查', 'initialization': '请求与状态检查',
    'perception': '观测与感知', 'localization': '观测与感知',
    'vlm': 'VLM 交互', 'vlm_request': 'VLM 交互', 'vlm_response': 'VLM 交互',
    'target_resolution': '目标解析', 'kinematics': '目标可行性',
    'interaction_position_verification': '目标可行性',
    'planning': '路径规划', 'path_generation': '路径规划',
    'planning_and_execution': '运动执行', 'execution': '运动执行',
    'grasp': '结果验证', 'release': '结果验证',
    'post_command_verification': '结果验证',
    'wrist_refinement': '目标解析', 'grasp_precheck': '目标可行性',
    'pour': '结果验证',
}


def error_category(error, *, stage=None):
    """Return the broad lifecycle category for a structured runtime error."""
    error = error if isinstance(error, dict) else {}
    code = str(error.get('error_code') or '').upper()
    message = str(error.get('error_message') or error.get('message') or '').lower()
    failed_stage = str(error.get('failed_stage') or stage or '').lower()

    if code.startswith(('VLM_REQUEST_', 'VLM_RESPONSE_')):
        return 'VLM 交互'
    if code in _ERROR_CATEGORY_BY_CODE:
        if code == 'COLLISION_DETECTED' and failed_stage in {'target_resolution', 'kinematics', 'interaction_position_verification'}:
            return '目标可行性'
        return _ERROR_CATEGORY_BY_CODE[code]
    if 'vlm' in message or 'vlm' in failed_stage:
        return 'VLM 交互'
    return _ERROR_CATEGORY_BY_STAGE.get(failed_stage, '请求与状态检查')


def _rejections(error):
    """Use one authoritative rejection list; never count flattened copies twice."""
    if not isinstance(error, dict):
        return []
    items = error.get('rejected')
    if isinstance(items, (list, tuple)) and items:
        return [item for item in items if isinstance(item, dict) and item.get('success') is not True]
    details = error.get('details')
    if isinstance(details, dict):
        return _rejections(details)
    return []


def _rejection_reason(item):
    reason = item.get('category') or item.get('reason') or item.get('error_code')
    if isinstance(reason, str) and reason in _REASONS:
        return reason
    nested = item.get('error')
    if isinstance(nested, dict) and nested.get('error_code') in _REASONS:
        return nested['error_code']
    # A contact report proves this candidate failed its collision check; it
    # does not establish why other candidates, or the whole search, failed.
    if list(_contacts(item)):
        return 'COLLISION_DETECTED'
    return 'unknown'


def _search_summary(error, fallback):
    code = error.get('error_code')
    details = error.get('details') if isinstance(error.get('details'), dict) else {}
    attempts = details.get('depth_attempts')
    rejected = _rejections(error)
    if code == 'GRASP_DEPTH_SEARCH_FAILED' and isinstance(attempts, (list, tuple)) and attempts:
        # Each depth owns its rejection records. The outer list is a copy.
        rejected = [item for attempt in attempts if isinstance(attempt, dict)
                    for item in _rejections(attempt.get('error') or attempt)]
        prefix = f'{len(attempts)} 档抓深均不可行'
    else:
        prefix = _SEARCH_FAILURES.get(code, fallback)
    if not rejected:
        if details.get('budget_exhausted'):
            return prefix + '：规划预算已耗尽，未证明不存在其他可行路径'
        if code in _SEARCH_FAILURES:
            return prefix
        return None
    counts = Counter(_rejection_reason(item) for item in rejected)
    reasons = [f'{_REASONS[key]} {count} 次' for key, count in counts.items()]
    summary = prefix + '：' + '；'.join(reasons)
    fallback = details.get('floor_fallback')
    if (code != 'PLACEMENT_HEIGHT_SEARCH_FAILED'
            and isinstance(fallback, dict) and fallback.get('success') is False):
        counts = Counter(_rejection_reason(item) for item in _rejections(fallback.get('error')))
        causes = '；'.join(f'{_REASONS[key]} {count} 次' for key, count in counts.items())
        summary += '；桌面底限兜底失败' + ('：' + causes if causes else '')
    if details.get('budget_exhausted'):
        summary += '；规划预算已耗尽，未证明不存在其他可行路径'
    return summary


def describe_error(error, fallback):
    error = error if isinstance(error, dict) else {}
    message = ' '.join(str(error.get('error_message') or error.get('message') or '').split())
    details = error.get('details') if isinstance(error.get('details'), dict) else {}
    code = error.get('error_code')
    category = error_category(error)
    if category == 'VLM 交互':
        if code == 'VLM_REQUEST_TIMEOUT':
            return 'VLM 请求超时'
        if code == 'VLM_REQUEST_FAILED':
            return 'VLM 请求失败' + (f'：{message}' if message else '')
        if code == 'VLM_RESPONSE_FAILED':
            cause = _CAUSES.get(message, message)
            return 'VLM 返回失败' + (f'：{cause}' if cause else '')
        if 'vlm response' in message.lower() or message.lower().startswith('vlm '):
            cause = _CAUSES.get(message, message)
            return 'VLM 返回失败：' + (cause if len(cause) <= 220 else cause[:217] + '…')
    if code == 'PLACEMENT_PERCEPTION_FAILED':
        return '放置感知失败，无法获得有效放置点'
    if code == 'PLACEMENT_HEIGHT_SEARCH_FAILED' and details.get('relative_region', {}).get('relation') in {'above', 'below'}:
        return '指定上下相对放置位姿不可行'
    if code == 'PATH_NOT_FOUND':
        planner = details.get('planner')
        budget = details.get('planning_time')
        if planner == 'rrt_connect':
            limit = f'{budget:g} s 规划预算内' if _number(budget) else '规划预算内'
            cause = f'RRT-Connect 在{limit}未找到无碰撞路径'
            preceding = details.get('preceding_contact_error')
            if isinstance(preceding, dict):
                return ('直线下探失败：' + describe_error(preceding, '下探规划失败') +
                        '；关节避障失败：' + cause)
            return cause
    contacts = list(_contacts(error))
    if code in _SEARCH_FAILURES or (not contacts and not message and not code):
        summary = _search_summary(error, fallback)
        if summary:
            return summary
    # Explicit non-collision failures keep their own evidence/message even
    # when a diagnostic payload also contains incidental contact records.
    if code in {'GRASP_FAILED', 'EXECUTION_TIMEOUT', 'PLANNING_TIMEOUT',
                'IK_FAILED', 'JOINT_LIMIT', 'ROBOT_JOINT_LIMIT',
                'JOINT_LIMIT_VIOLATION', 'TRAVEL_LIMIT', 'POSE_VERIFICATION_FAILED'}:
        contacts = []
    if contacts:
        # Prefer actual penetration, otherwise report the smallest clearance.
        contacts.sort(key=lambda c: c['distance'] if _number(c.get('distance')) else float('inf'))
        pair = contacts[0]
        first = pair.get('geom1', pair.get('body1', '?'))
        second = pair.get('geom2', pair.get('body2', '?'))
        distance = pair.get('distance')
        if _number(distance) and distance < 0:
            cause = f'{first} 与 {second} 穿透 {-distance * 1000:.3f} mm'
        elif _number(distance) and distance > 0:
            cause = f'{first} 与 {second} 安全间距不足，当前 {distance * 1000:.3f} mm'
        else:
            cause = f'{first} 与 {second} 接触或碰撞'
        margin = details.get('safety_distance', details.get('safety_distance_m'))
        if _number(margin) and _number(distance) and distance >= 0:
            cause += f'，要求 {margin * 1000:.3f} mm'
        if code == 'PATH_CONSTRAINT_INFEASIBLE':
            cause += '，无法按指定路径运动'
        return cause

    joint = details.get('joint')
    if joint and code == 'PATH_CONSTRAINT_INFEASIBLE':
        step, maximum = details.get('step'), details.get('maximum_step')
        if _number(step) and _number(maximum):
            return f'{joint} 单步变化 {step:.4f} rad，超过允许 {maximum:.4f} rad'
    joints = details.get('joints') or ([details] if joint else [])
    if joints and code in {'ROBOT_JOINT_LIMIT', 'JOINT_LIMIT', 'JOINT_LIMIT_VIOLATION'}:
        item = joints[0]
        value = item.get('current', item.get('value'))
        lower, upper = item.get('lower'), item.get('upper')
        if all(_number(v) for v in (value, lower, upper)):
            return f"{item.get('joint', '?')} 当前 {value:.4f} rad，允许范围 [{lower:.4f}, {upper:.4f}]"
    if code == 'TRAVEL_LIMIT' and all(_number(details.get(k)) for k in ('requested', 'limit')):
        unit = details.get('unit', '')
        return f"请求行程 {details['requested']:.4f} {unit}，超过允许 {details['limit']:.4f} {unit}"
    if code == 'GRASP_FAILED':
        if error.get('failed_stage') == 'post_command_verification' and message:
            return message
        evidence = error.get('evidence') or details.get('evidence') or {}
        evidence = evidence if isinstance(evidence, dict) else {}
        if _number(evidence.get('relative_position_error_m')) and evidence['relative_position_error_m'] > .005:
            return f"持物相对夹爪滑移 {evidence['relative_position_error_m'] * 1000:.2f} mm"
        if _number(error.get('contact_loss_duration_s')):
            return f"持物接触持续丢失 {error['contact_loss_duration_s']:.3f} s"
    if message:
        cause = _CAUSES.get(message, message)
        # Preserve a useful original cause for unknown errors, without dumping a report.
        return cause if len(cause) <= 240 else cause[:237] + '…'
    return fallback + '；上游未提供具体失败原因'


# User-facing text is shared with the web bridge. Reports retain the original
# code, exception, contacts and distances for diagnosis.
_PUBLIC_MESSAGES = {
    'DIRECTION_UNRESOLVED': '机器人无法确定要往哪个方向移动。',
    'SEMANTIC_DIRECTION_AMBIGUOUS': '移动方向有几种理解，请说明是往哪一边。',
    'AABB_FACE_AMBIGUOUS': '机器人无法确定要操作物体的哪一面。',
    'FRAME_TRANSFORM_FAILED': '机器人没能把目标的位置对应到当前场景里。',
    'SINGULARITY_RISK': '机械臂在这个姿势下很难平稳移动，需要换个角度。',
    'EXECUTION_FAILED': '机械臂没能完成要求的动作。',
    'TARGET_NOT_REACHED': '机械臂没能到达要求的位置。',
    'POSE_VERIFICATION_FAILED': '动作结束时，物体或机械臂的位置和要求的位置对不上。',
    'INVALID_REQUEST': '这一步的操作要求不完整，机器人无法执行。',
    'NOT_IMPLEMENTED': '机器人暂时还不会做这个动作。',
    'UNKNOWN_STRATEGY': '机器人暂时还不会按这种方式移动。',
    'SCENE_CHANGED': '场景已经变化，需要根据现在的位置重新规划。',
    'CONTROLLER_NOT_READY': '机器人还没准备好，请稍后再试。',
    'OBJECT_NOT_HELD': '夹爪里没有抓稳物体，无法继续这一步。',
    'PUT_TARGET_IS_HELD_OBJECT': '手里拿的物体和要放到的位置是同一个，请换一个放置目标。',
    'RETREAT_REFERENCE_MISSING': '机器人无法确定该从哪里退开。',
    'GLOBAL_PERCEPTION_HOME_FAILED': '机械臂没能回到观察场景的位置，无法开始这次任务。',
    'TARGET_DESCRIPTION_AMBIGUOUS': '有多个物体符合描述，请说明要操作哪一个。',
    'INSTANCE_AMBIGUOUS': '有多个物体符合描述，请说明要操作哪一个。',
    'MODEL_NOT_FOUND': '找不到这个物体的模型，机器人无法确认它的形状。',
    'TARGET_NOT_FOUND': '机器人没找到目标物体，请确认它在镜头里。',
    'HANDLE_POSE_ESTIMATION_FAILED': '机器人没看清把手的位置和朝向。',
    'GRASP_LOCALIZATION_FAILED': '机器人没看清应该从哪里抓住物体。',
    'PLACEMENT_PERCEPTION_FAILED': '机器人没看清可以把物体放在哪里。',
    'PLACEMENT_REGION_UNOBSERVED': '镜头看不到指定的放置区域，请移开遮挡物或换个观察角度。',
    'DEPTH_UNAVAILABLE': '相机没测到目标的距离，机器人无法确定它的位置。',
    'SENSOR_DATA_UNAVAILABLE': '机器人没有收到观察场景所需的相机数据。',
    'VLM_DEPTH_INVALID': '相机测到的距离无法用来定位这个物体。',
    'VLM_REQUEST_FAILED': '识别物体的服务没有正常响应，请稍后再试。',
    'VLM_REQUEST_TIMEOUT': '等待识别物体的时间太久了，请稍后再试。',
    'VLM_RESPONSE_FAILED': '机器人没能从识别结果中确定目标。',
    'REFERENCE_INVALID': '机器人找不到指令中用作参照的物体或位置。',
    'PLACEMENT_HEIGHT_SEARCH_FAILED': '试了几个高度，都没找到能安全放下物体的位置。',
    'PLACEMENT_POSE_INFEASIBLE': '机械臂没法从这个位置安全地放下物体。',
    'GRASP_DEPTH_SEARCH_FAILED': '试了几个抓取深度，都没找到能安全抓住物体的位置。',
    'GRASP_BELOW_TABLE_FLOOR': '夹爪伸到抓取位置时会离桌面太近。',
    'NO_VALID_APPROACH': '机械臂没找到能安全靠近目标的路线。',
    'PREPOINT_COLLISION': '机械臂靠近目标时没有足够的活动空间。',
    'CONTACT_PATH_COLLISION': '从目标旁边伸过去时，机械臂没有足够的活动空间。',
    'CONTACT_PATH_UNREACHABLE': '机械臂能靠近目标，但没找到能一路伸到接触位置的姿势。',
    'CONTACT_PATH_PLANNING_FAILED': '机械臂没找到能安全接触目标的路线。',
    'GRASP_OPENING_COLLISION': '夹爪张开时空间不够，可能碰到周围物体。',
    'GRASP_CLOSURE_COLLISION': '夹爪合拢时空间不够，可能碰到周围物体。',
    'GRASP_CLOSURE_INFEASIBLE': '夹爪没找到能安全合拢并抓稳物体的位置。',
    'GRASP_FAILED': '夹爪没能稳稳抓住物体。',
    'GRASP_NOT_CONFIRMED': '夹爪合上了，但机器人没能确认已经抓稳物体。',
    'CONTACT_LOST': '夹爪与物体失去了接触，无法继续这个动作。',
    'CONTACT_NOT_ESTABLISHED': '夹爪没能接触到目标，无法继续这个动作。',
    'PAYLOAD_NOT_FOUND': '物体离开了夹爪，机器人重新寻找后仍没找到它。',
    'PAYLOAD_REGRASP_FAILED': '物体离开了夹爪，机器人再次尝试也没能抓稳。',
    'GRIPPER_OPENING_TIMEOUT': '夹爪没能在规定时间内张开。',
    'RELEASE_FAILED': '夹爪没能顺利放开物体。',
    'TARGET_POSE_COLLISION': '机械臂在目标位置没有足够的活动空间。',
    'COLLISION_DETECTED': '这条路线没有足够的空间让机械臂安全通过。',
    'CLEARANCE_INSUFFICIENT': '机械臂离周围物体太近，无法安全通过。',
    'PATH_CONSTRAINT_INFEASIBLE': '机械臂没找到能沿指定路线连续移动的姿势。',
    'CUROBO_FAILED': '机械臂没找到从当前位置安全到达目标的路线。',
    'CUROBO_TIMEOUT': '机器人在规定时间内没找到能安全到达目标的路线。',
    'PLANNING_TIMEOUT': '机器人在规定时间内没找到合适的路线。',
    'CUROBO_WORKER_EXITED': '负责计算机械臂路线的服务中途停止了，请稍后再试。',
    'CUROBO_CUDA_FATAL': '负责计算机械臂路线的服务出了故障，请检查服务状态。',
    'CUROBO_SCENE_SYNC_MISS': '机器人还没拿到最新的场景，无法计算路线。',
    'TRAJECTORY_INVALID': '算出的动作无法安全执行。',
    'EXECUTION_TIMEOUT': '机械臂没能在规定时间内到达目标位置。',
    'ACTUATOR_TRACKING_FAILED': '机械臂没能跟上预定动作。',
    'STOPPED_BY_SAFETY': '机器人检测到动作有风险，已经停下。',
    'FORCE_LIMIT': '机器人检测到用力过大，已经停下。',
    'TRAVEL_LIMIT': '要求移动的距离或角度超过了这个部件的活动范围。',
    'JOINT_LIMIT': '要移动的部件已经到了活动范围的边界。',
    'DOOR_TARGET_NOT_REACHED': '门没能转到要求的角度。',
    'DRAWER_TARGET_NOT_REACHED': '抽屉没能移到要求的位置。',
    'PUSH_PULL_TIMEOUT': '机器人没能在规定时间内完成推拉动作。',
    'PUSH_PULL_EXECUTION_ERROR': '机器人没能完成推拉动作。',
    'POUR_OUTLET_DRIFT': '倾倒时容器口偏离了目标位置。',
    'POUR_OPENING_NOT_DOWN': '容器口没能转到可以倒出东西的角度。',
    'POUR_MOTION_FAILED': '机器人没找到能顺利倾倒的动作。',
    'POUR_EXECUTION_FAILED': '机器人没能完成倾倒动作。',
    'INVALID_ARC_DEFINITION': '机器人无法确定这一步要沿哪条弧线移动。',
}

_PUBLIC_CATEGORY = {
    '请求与状态检查': '机器人没能完成这一步。',
    '观测与感知': '机器人没看清目标的位置或朝向。',
    'VLM 交互': '机器人没能从相机画面中识别出目标。',
    '目标解析': '机器人没能确定要移动到的位置或朝向。',
    '目标可行性': '机械臂没找到能安全到达目标的姿势。',
    '路径规划': '机械臂没找到从当前位置安全到达目标的路线。',
    '运动执行': '机械臂没能完成要求的动作。',
    '结果验证': '机器人无法确认这一步已经完成。',
}


def _grasp_preview_message(error):
    reasons = []
    for item in _rejections(error):
        reason = str(item.get('reason') or '').lower()
        phase = item.get('phase')
        if reason in {'goal_collision', 'grasp_geometry_collision'} or (
                item.get('status') == 'rejected' and item.get('contacts')):
            contacts = list(_contacts(item))
            table = [c for c in contacts if any(
                str(c.get(key, '')).lower().split('__')[0] in {'worktable', 'work_table', 'table'}
                for key in ('geom1', 'geom2', 'body1', 'body2'))]
            if any(_number(c.get('distance')) and c['distance'] < 0 for c in table):
                text = '有的抓法会让机械臂碰到工作台'
            elif table:
                text = '有的抓法会让机械臂离工作台太近'
            elif any(c.get('self_collision') for c in contacts):
                text = '有的抓法会让机械臂自己的部件靠得太近'
            else:
                text = '有的抓法没有足够的活动空间'
        elif phase in ('pull', 'push') and ('no valid solution' in reason or 'ik' in reason):
            action = '拉动' if phase == 'pull' else '推动'
            text = f'有的姿势能对准把手，但要继续{action}时，机械臂没法跟着把手移动'
        elif phase == 'retreat':
            text = '机器人没找到松开把手后能安全退开的路线'
        elif phase in ('pull', 'push'):
            action = '拉动' if phase == 'pull' else '推动'
            text = f'机器人没找到抓住把手后能安全{action}它的路线'
        elif reason == 'grasp_below_table_floor':
            text = '夹爪伸到抓取位置时离桌面太近'
        else:
            continue
        if text not in reasons:
            reasons.append(text)
    return '。'.join(reasons) + '。' if reasons else '机器人没找到能安全完成这个动作的抓法。'


def frontend_error(payload):
    """Render a control failure without exposing codes, simulator names or raw logs."""
    error = payload if isinstance(payload, dict) else {}
    code = str(error.get('error_code') or '').upper()
    stage = str(error.get('failed_stage') or error.get('stage') or '')
    raw = str(error.get('error_message') or error.get('message') or '').lower()
    if code == 'GRASP_PRECHECK_FAILED':
        return _grasp_preview_message(error)
    evidence = error.get('evidence')
    if code == 'GRASP_FAILED' and (stage == 'post_command_verification' or
                                   isinstance(evidence, dict) and evidence.get('contact_lost')):
        return '夹爪没能一直抓稳物体，机器人无法确认物体还在手里。'
    if code in {'EXECUTION_FAILED', 'EXECUTION_TIMEOUT'} and (
            'goal_not_converged' in raw or 'timed out' in raw):
        return '机械臂没能在规定时间内到达目标位置。'
    if code in {'ROBOT_JOINT_LIMIT', 'JOINT_LIMIT_VIOLATION'}:
        return '要做这个动作，机械臂的关节需要转过允许的角度。'
    if code == 'PATH_CONSTRAINT_INFEASIBLE' and any(_contacts(error)):
        return '沿指定路线移动时空间不够，机械臂无法安全通过。'
    if code in _PUBLIC_MESSAGES:
        return _PUBLIC_MESSAGES[code]
    if not code:
        if raw.startswith(('initial state collides', 'initial assembled robot collides', 'start state is in collision')):
            return '机械臂在起始位置就和周围物体或自身部件靠得太近，无法安全开始移动。'
        if 'api_key is missing' in raw and 'vlm' in raw:
            return '相机画面识别服务还没配好，暂时无法确认目标位置。'
        if 'shared global observation failed' in raw or '起始全局感知未完成' in raw:
            return '开始动作前，机器人没看清这次任务需要操作的位置。'
        if 'cuda out of memory' in raw:
            return '计算路线时显存不足，机器人无法继续。'
        if 'gripper contact' in raw or 'is not holding' in raw:
            return '机器人没能确认夹爪已经抓稳物体。'
        if 'shared pour outlet drifted' in raw or 'missed rendezvous' in raw:
            return '两只机械臂没能把容器口和接收位置对准。'
        if 'arm worker exited' in raw:
            return '一只机械臂中断了任务，两只机械臂无法继续配合。'
        if stage == 'validation':
            return '机器人无法按这次提供的场景和动作要求开始任务。'
        if stage.endswith('initialization') or stage == 'curobo_startup_warmup':
            return '机器人没能准备好这次任务所需的场景或运动服务。'
    return _PUBLIC_CATEGORY[error_category(error, stage=stage)]
