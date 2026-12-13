"""Same-scene motion with OLS object interaction targets."""
from __future__ import annotations
import argparse
import json
import os
import re
import sys
from pathlib import Path
from time import perf_counter

import numpy as np

from demo.error_messages import error_from_exception, user_error
from collision.backends.simplatform_fcl import CollisionResult
from execution import ExecutionBackendRegistry, SceneResourceCoordinator, SceneStateSynchronizer
from execution.resources import component, pose_matrix
from demo.output_layout import prepare_output, command_view, summary_view, write_metrics, output_lock, write_command_result
from skills.atomic_action.perception.vlm_estimate.timing import command_timing_scope, start_command, stamp_command

ROOT = Path(__file__).resolve().parents[1]
if os.name == 'nt':
    DEFAULT_SIMPLATFORM_LIBRARY = ROOT / 'libraries' / 'simplatform' / 'bin' / 'sim_platform_c.dll'
else:
    _linux_fcl_candidates = (
        ROOT.parent / '_thirdparty' / 'SimPlatform-main' / 'build' / 'linux' / 'sim_platform_c.so',
        ROOT / 'libraries' / 'simplatform' / 'source' / 'SimPlatform-main' / 'build' / 'linux' / 'sim_platform_c.so',
    )
    DEFAULT_SIMPLATFORM_LIBRARY = next(
        (path for path in _linux_fcl_candidates if path.is_file()), _linux_fcl_candidates[0])


class DemoCollisionOverrideChecker:
    """Temporarily suppress collision rejection for an explicit demo fallback.

    The wrapped checker still owns all scene synchronization and diagnostics.
    Only ``check``/``check_path`` return an empty result while the orchestration
    is showing the collision-ignoring fallback; ordinary runs never enable it.
    """

    def __init__(self, checker):
        object.__setattr__(self, '_checker', checker)
        object.__setattr__(self, '_ignore_collisions', False)

    def __getattr__(self, name):
        return getattr(self._checker, name)

    def __setattr__(self, name, value):
        if name in {'_checker', '_ignore_collisions'}:
            object.__setattr__(self, name, value)
        else:
            setattr(self._checker, name, value)

    def set_demo_ignore_collisions(self, enabled):
        object.__setattr__(self, '_ignore_collisions', bool(enabled))

    def _empty(self):
        return CollisionResult(False, float('inf'), ())

    def check(self, joints, **kwargs):
        return self._empty() if self._ignore_collisions else self._checker.check(joints, **kwargs)

    def check_path(self, waypoints, **kwargs):
        return self._empty() if self._ignore_collisions else self._checker.check_path(waypoints, **kwargs)

    def validate_execution_path(self, waypoints, **kwargs):
        # The direct planner prefers this richer validation hook when it is
        # available. Keep the visual fallback override consistent with the
        # ordinary check/check_path methods.
        validator = getattr(self._checker, 'validate_execution_path', None)
        if self._ignore_collisions:
            return self._empty()
        if callable(validator):
            return validator(waypoints, **kwargs)
        return self._checker.check_path(waypoints, **kwargs)


def serializable(value):
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(type(value).__name__)


def _write_json(path, value):
    """Write a report atomically so Windows readers cannot interrupt it."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f'.{target.name}.{os.getpid()}.tmp')
    payload = json.dumps(value, indent=2, default=serializable)
    try:
        temporary.write_text(payload, encoding='utf-8')
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _write_command_report(output_dir, index, row):
    """Persist one command per JSONL line, with separately stored trajectory arrays."""
    output = Path(output_dir) / 'commands'
    output.mkdir(parents=True, exist_ok=True)
    stamp_command(row)
    command_id = re.sub(r'[^A-Za-z0-9_.-]+', '_', str(row.get('command_id', index)))
    stem = f'step_{int(index):03d}_command_{command_id}'
    target = output / 'results.jsonl'
    row['step_index'] = int(index)
    write_command_result(target, command_view(row, output_dir, stem, _write_json), serializable)
    return target


SUCCESS_ACTIONS = {
    'approach': '已接近目标', 'retreat': '已远离目标',
    'move_to': '已移动到目标', 'lift_up': '已竖直抬升',
    'put_down': '已竖直下降', 'shift_down': '已竖直下降',
    'pick': '已抓取目标', 'put': '已放置到目标',
    'grasp': '已抓取目标', 'release': '已释放目标',
    'push': '已推动目标', 'pull': '已拉动目标', 'pour': '已完成倒水动作',
}
ERROR_DESCRIPTIONS = {
    'GRASP_FAILED': '未能维持稳定抓持',
    'IK_FAILED': '逆运动学求解失败',
    'TARGET_UNREACHABLE': '目标超出机械臂可达范围',
    'PATH_NOT_FOUND': '未找到满足约束的运动路径',
    'PLANNING_FAILED': '未能生成满足约束的轨迹',
    'EXECUTION_TIMEOUT': '执行超时，未在规定时间内到达目标',
    'EXECUTION_FAILED': '轨迹执行失败',
    'TRAJECTORY_INVALID': '轨迹数据不满足执行要求',
    'JOINT_LIMIT_VIOLATION': '关节位置超出允许范围',
    'INVALID_REQUEST': '请求参数不符合要求',
    'CONTROLLER_NOT_READY': '控制器尚未就绪',
    'SCENE_CHANGED': '场景状态已变化，当前规划失效',
    'STOPPED_BY_SAFETY': '运动被安全检查中止',
    'COLLISION_DETECTED': '运动受到碰撞限制',
    'ROBOT_JOINT_LIMIT': '机械臂达到关节限位',
    'JOINT_LIMIT': '目标机构达到关节限位',
    'TRAVEL_LIMIT': '请求行程超过允许范围',
    'PATH_CONSTRAINT_INFEASIBLE': '无法满足连续路径约束',
    'CONTACT_NOT_ESTABLISHED': '未建立有效接触',
    'CONTACT_LOST': '目标接触或抓持丢失',
    'FORCE_LIMIT': '接触力超过上限',
    'PUSH_PULL_TIMEOUT': '推拉执行超时',
    'TARGET_NOT_REACHED': '未达到请求的运动终点',
    'DOOR_TARGET_NOT_REACHED': '柜门未达到目标角度',
    'DRAWER_TARGET_NOT_REACHED': '抽屉未达到目标开度',
    'ACTUATOR_TRACKING_FAILED': '机械臂未能跟踪到规划终点',
    'TARGET_RESOLUTION_FAILED': '目标位姿解析失败',
    'PUT_TARGET_IS_HELD_OBJECT': '放置目标就是当前持物，不能放到自身',
    'PREPOINT_UNREACHABLE': '所有预接近位姿均无可用逆解',
    'PREPOINT_COLLISION': '所有预接近位姿均发生碰撞',
    'CONTACT_PATH_UNREACHABLE': '预接近点到目标的直线路径无可用逆解',
    'CONTACT_PATH_COLLISION': '预接近点到目标的直线路径发生碰撞',
    'CONTACT_PATH_PLANNING_FAILED': '预接近点到目标的直线路径规划失败',
    'NO_VALID_APPROACH': '预接近点或接触路径均不可行',
    'TARGET_POSE_UNREACHABLE': '目标交互位姿无可用逆解',
    'TARGET_POSE_COLLISION': '目标交互位姿发生碰撞',
    'NO_VALID_TARGET_POSE': '目标交互位姿候选均不可用',
    'GRASP_CLOSURE_INFEASIBLE': '没有可完成夹爪闭合的抓取位姿',
    'GRASP_PRECHECK_FAILED': '抓取候选几何或接触路径检查全部失败',
    'JOINT_CONFIGURATION_SEARCH_FAILED': '关节构型搜索未找到可用路径',
    'GRASP_DEPTH_SEARCH_FAILED': '0～30 mm 抓深搜索及桌面底限兜底均失败',
    'GRASP_CLOSURE_COLLISION': '夹爪闭合时发生碰撞',
    'GRASP_OPENING_COLLISION': '夹爪张开时发生碰撞',
    'POSE_VERIFICATION_FAILED': '执行后的位姿超出允许误差',
}
STAGE_DESCRIPTIONS = {
    'state_sync': '场景状态同步失败', 'conversion': '命令转换失败',
    'target_resolution': '目标位姿解析失败', 'planning': '运动规划失败',
    'planning_and_execution': '运动规划或执行失败',
    'interaction_position_verification': '交互位姿校验失败',
    'grasp': '抓取失败', 'release': '释放失败',
    'push_pull': '机构操作失败',
    'pull_push': '机构操作失败',
}


def command_target_name(command, scene):
    """Show the scene object's name while retaining named targets such as home."""
    parameters = command['parameters']
    if command['skill_name'] in {'push', 'pull'}:
        return 'end_effector'
    target = parameters.get('target')
    if command.get('skill_name') == 'pour':
        target = f"{parameters.get('source')}→{parameters.get('target')}"
    for obj in scene['objects']:
        if str(obj['object_id_in_scene']) == str(target):
            name = obj['object_name_in_scene']
            link = parameters.get('link')
            if link is None and command['skill_name'] in {'push', 'pull'}:
                links = component(obj, 'ArticulatedModel').get('links', [])
                link = links[0] if len(links) == 1 else None
            return f"{name}.{link}" if link else name
    return str(target)


def step_message(command, *, success, error=None, stage=None, target_name=None, status=None):
    """Concise Chinese outcome for the two-line command progress display."""
    target = target_name if target_name is not None else command['parameters'].get('target')
    if success and status == 'skipped' and command['skill_name'] == 'approach':
        return f"跳过预接近 {target}，下一步从当前位置抓取"
    if success and status != 'suspend':
        if command['skill_name'] in {'move_to', 'put', 'approach'}:
            relation = command['parameters'].get('relation', 'at')
            direction = {'front': '前方', 'behind': '后方', 'left': '左侧',
                         'right': '右侧', 'above': '上方', 'below': '下方'}.get(relation)
            if direction:
                target = f'{target} {direction}'
        return f"success: {SUCCESS_ACTIONS.get(command['skill_name'], '已完成目标')} {target}"
    error = error if isinstance(error, dict) else {}
    category, description = user_error(error, target_name=target, stage=stage,
        fallback='操作未能完成，请检查场景和操作指令。')
    description = description.replace('|', '｜')
    if status == 'suspend':
        description = f'任务中止，{target} 未完成目标；{description}'
    return f"error|{category}|{description}"


def _default_output_dir(command_file):
    """Return the per-command output directory used when none is specified."""
    command_path = Path(command_file).expanduser().resolve()
    # Accept both the new layout (commands.xxx/commands.xxx.json) and a
    # legacy flat command file, while always placing output in commands.xxx/output.
    if command_path.parent.name == command_path.stem:
        return command_path.parent / 'output'
    return command_path.parent / command_path.stem / 'output'


def _command_motions(row):
    phases = row.get('substeps')
    for phase in phases if isinstance(phases, list) else [row]:
        if isinstance(phase, dict):
            motion = phase.get('result')
            if not isinstance(motion, dict) or 'timing' in phase:
                motion = phase
            yield phase.get('phase', 'move'), motion


def _write_command_planning_timing(output_dir, index, row):
    """Write compact planning-stage timings for one command and its motion phases."""
    stamp_command(row)
    motions = []
    for phase, item in _command_motions(row):
        timing = item.get('timing')
        if not isinstance(timing, dict):
            continue
        trajectory = item.get('trajectory') or {}
        diagnostics = trajectory.get('diagnostics', {}) if isinstance(trajectory, dict) else {}
        timing_s = {
            key: value for key, value in timing.items()
            if key not in {'execution', 'total'} and isinstance(value, (int, float))
        }
        planner_details = {
            key: diagnostics[key] for key in
            ('algorithm', 'planning_stages_s', 'planning_proxy_cache', 'shortcut', 'trajopt', 'smoothing', 'collision_state_cache', 'path_quality',
             'configuration_selection', 'gpu_collision_validation')
            if key in diagnostics
        }
        ik_details = diagnostics.get('ik_branch_selection')
        if isinstance(ik_details, dict):
            planner_details['ik_branch_selection'] = {
                key: ik_details[key] for key in
                ('candidate_count', 'evaluated_count', 'selected_branch', 'explicit_seed',
                 'search_mode', 'ik_cache_hits', 'collision_cache_hits')
                if key in ik_details
            }
        timing_details = diagnostics.get('time_parameterization')
        if isinstance(timing_details, dict):
            planner_details['time_parameterization'] = {
                key: timing_details[key] for key in
                ('backend', 'path_interpolator', 'collision_fallback', 'trajectory_sampling_s',
                 'linear_path_validation_s', 'collision_validation_s', 'circular_path_validation_s',
                 'validation_waypoint_count', 'planner_waypoint_count',
                 'collision_resolution_rad', 'spline_subdivisions', 'path_validation_cache_enabled',
                 'validation_waypoints_identical_to_planner', 'path_validation_cache')
                if key in timing_details
            }
        motions.append({
            'phase': phase,
            'planner': trajectory.get('planner'),
            'planning_mode': (item.get('selection') or {}).get('planning_mode'),
            'timing_s': timing_s,
            'planner_diagnostics': planner_details,
        })
    command_id = str(row.get('command_id', 'command'))
    relative_path = Path('metrics') / 'planning.jsonl'
    target = Path(output_dir) / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target_resolution_timing = row.get('target_resolution_timing_s')
    target_resolution = row.get('target_resolution')
    if not isinstance(target_resolution_timing, dict) and isinstance(target_resolution, dict):
        target_resolution_timing = target_resolution.get('resolution_timing_s')
    entry = {
        'command_id': command_id,
        'skill_name': row.get('skill_name'),
        'success': row.get('success'),
        'planning_preparation_s': _command_planning_time(row),
        'retry_planning_s': row.get('retry_planning_s', 0.),
        'target_preparation_s': row.get('target_preparation_s', 0.),
        'target_resolution_timing_s': target_resolution_timing or {},
        'vlm_request_s': _command_vlm_request_time(row),
        'vlm_request_count': row.get('vlm_request_count', 0),
        'vlm_failed_request_count': row.get('vlm_failed_request_count', 0),
        'pose_search_precheck_count': len(row.get('pose_search_precheck', [])),
        'successful_distance_m': row.get('successful_distance_m'),
        'motions': motions,
    }
    for motion in motions:
        details = motion['planner_diagnostics']
        selection = details.get('configuration_selection')
        if isinstance(selection, dict):
            details['configuration_selection'] = {key: value for key, value in selection.items()
                                                  if key != 'candidate_timings'}
        if isinstance(details.get('ik_branch_selection'), dict):
            details['ik_branch_selection'].pop('rejected', None)
    write_metrics(target, entry, serializable)
    row['planning_timing_file'] = relative_path.as_posix()
    return relative_path


def _command_vlm_request_time(row):
    """Read request-entry measurements, never infer time from perception results."""
    stamp_command(row)
    value = row.get('vlm_request_s')
    if isinstance(value, (int, float)) and not isinstance(value, bool) and np.isfinite(value) and value >= 0:
        return float(value)
    return None


def _command_planning_time(row):
    """Sum disjoint preparation intervals; inclusive subtotals take precedence."""
    planning_s = float(row.get('target_preparation_s', 0.)) + row.get('retry_planning_s', 0.)
    planning_s += sum(float(item.get('elapsed_s', 0.)) for item in row.get('pose_search_precheck', []))
    for _, item in _command_motions(row):
        timing = item.get('timing')
        if not isinstance(timing, dict):
            continue
        value = timing.get('pre_execution_total')
        if isinstance(value, (int, float)):
            planning_s += float(value)
            continue
        fields = ('validation', 'context', 'selection', 'path_generation',
                  'planning', 'trajectory_preparation', 'posture_scoring')
        measured = [float(timing[key]) for key in fields if isinstance(timing.get(key), (int, float))]
        if measured:
            planning_s += sum(measured)
            continue
        attempt = timing.get('curobo_attempt')
        if isinstance(attempt, (int, float)):
            planning_s += float(attempt)
        elif ((timing.get('failed_stage') == 'planning') or
              (isinstance(item.get('error'), dict) and item['error'].get('failed_stage') == 'planning')) \
                and isinstance(timing.get('total'), (int, float)):
            planning_s += float(timing['total'])
    return planning_s


def _command_curobo_warmup_time(row):
    durations = []
    for _, item in _command_motions(row):
        diagnostics = (item.get('trajectory') or {}).get('diagnostics', {})
        if diagnostics.get('curobo', {}).get('planner_reused') is not False:
            continue
        preparation = (item.get('timing') or {}).get('preparation')
        if preparation is None:
            preparation = diagnostics.get('planning_stages_s', {}).get('preparation')
        if isinstance(preparation, (int, float)) and np.isfinite(preparation) and preparation >= 0:
            durations.append(preparation)
    return sum(durations) if durations else None


def _print_command_timing(row):
    """Print all motion preparation, excluding VLM calls and execution."""
    planning_s = _command_planning_time(row)
    row['planning_preparation_s'] = planning_s
    warmup_s = _command_curobo_warmup_time(row)
    wall_s = row.get('wall_s') if row.get('skill_name') == 'pour' else None
    _print_timing(row.get('command_id', 'unknown'), planning_s, warmup_s, _command_vlm_request_time(row), wall_s)


def _print_timing(command_id, planning_s, warmup_s, vlm_request_s, wall_s=None):
    parts = [f"timing|command={command_id}", f"planning={planning_s:.3f}s"]
    if wall_s is not None:
        parts.append(f'wall={wall_s:.3f}s')
    if warmup_s is not None:
        parts.append(f'curobo_warmup={warmup_s:.3f}s')
    if vlm_request_s is not None:
        parts.append(f'vlm_request={vlm_request_s:.3f}s')
    print('|'.join(parts), flush=True)


class _TaskConsole:
    def __init__(self, originals, expanded, owners):
        self.total = len(originals)
        self.groups = {}
        offset = 0
        for number, parent in enumerate(originals, 1):
            first = expanded[offset]
            owner = owners.get(first['command_id'])
            steps = owner.steps if owner else [first]
            for step in steps:
                self.groups[step['command_id']] = (number, parent, owner)
            offset += len(steps)
        self.number = None
        self.owner = None

    def start(self, command, scene):
        number, parent, self.owner = self.groups[command['command_id']]
        self.failure_printed = False
        if number == self.number:
            return
        self.number = number
        self.parent = parent
        self.planning = 0.
        self.vlm = self.warmup = None
        params = parent['parameters']
        def target(params):
            return command_target_name({'skill_name': parent['skill_name'], 'parameters': params}, scene)
        if parent['skill_name'] == 'PickAndPlace':
            self.target = target(params['PickUp'])
            label = f"{self.target} → {target(params['PlaceOn'])}"
        else:
            self.target = target({'target': params.get('target')}) if self.owner else target(params)
            label = self.target
        print(f"[{number}/{self.total}] {parent['skill_name']}({label})", flush=True)

    def account(self, row):
        self.planning += _command_planning_time(row)
        warmup = _command_curobo_warmup_time(row)
        if warmup is not None:
            self.warmup = (self.warmup or 0.) + warmup
        vlm = _command_vlm_request_time(row)
        if vlm is not None:
            self.vlm = (self.vlm or 0.) + vlm

    def label(self, command, target):
        skill = command['skill_name']
        if self.owner and skill in {'push', 'pull', 'lift_up'}:
            target = self.target
        return f"{skill}({target})"

    def failed(self, command, target):
        print(f"failed: {self.label(command, target)}", flush=True)
        self.failure_printed = True

    def finish(self, command, row, target, error, stage, status):
        message = step_message(command, success=bool(row.get('success')), error=error,
                               stage=stage, target_name=target, status=status)
        if not self.owner:
            print(message, flush=True)
            _print_command_timing(row)
            return
        self.account(row)
        if row.get('success') and status != 'suspend':
            print(f"{'skipped' if status == 'skipped' else 'success'}:  {self.label(command, target)}", flush=True)
        else:
            if not self.failure_printed:
                self.failed(command, target)
            print(f"error: {message.removeprefix('error|')}", flush=True)
        if not row.get('success') or command['command_id'] == self.owner.steps[-1]['command_id']:
            _print_timing(self.parent['command_id'], self.planning, self.warmup, self.vlm)


def _run_global_perception(resolver, commands, resources):
    from demo.interaction.global_perception import prepare

    started = perf_counter()
    with command_timing_scope():
        start_command('global_perception')
        try:
            result = prepare(resolver, commands, resources)
        except Exception as exc:
            result = {'status': 'failed', 'reason': str(exc)}
        timing = {'command_id': 'global_perception'}
        stamp_command(timing)
    result['elapsed_s'] = perf_counter() - started
    result['vlm_request_s'] = timing.get('vlm_request_s', 0.)
    result['vlm_request_count'] = timing['vlm_request_count']
    print(f"timing|global_perception={result['elapsed_s']:.3f}s", flush=True)
    return result


def _global_perception_home_request(resources):
    """Return the authored home target, falling back to the named-state API.

    The authored scene may provide a robot-specific home posture.  Using it
    when present avoids silently replacing a non-UR5e home with the generic
    six-joint default in :class:`JointMove`.
    """
    named_targets = resources.scene.get('named_targets', {})
    home = named_targets.get('home', {}) if isinstance(named_targets, dict) else {}
    request = home.get('request') if isinstance(home, dict) else None
    if isinstance(request, dict) and isinstance(request.get('target'), dict):
        return json.loads(json.dumps(request))
    return {
        'target': {'type': 'named_state', 'state_name': 'home'},
        'motion': {'path_type': 'joint', 'phase': 'transit'},
        'planning': {'planner_type': 'auto'},
    }


def _use_curobo(request, *, gpu=False):
    planner = request.get('planning', {}).get('planner_type', 'auto')
    return planner == 'curobo' or (gpu and planner == 'auto')


def _resolve_command_file(command_file):
    """Resolve a command path, including a bare commands.xxx.json filename."""
    command_path = Path(command_file).expanduser()
    if command_path.is_file():
        return command_path
    if not command_path.is_absolute() and command_path.parent == Path('.'):
        for request_dir in sorted((ROOT / 'requests').glob(f'{command_path.stem}')):
            organized = request_dir / command_path.name
            if organized.is_file():
                return organized
    return command_path


def _default_gpu_mode(explicit):
    if explicit is not None:
        return bool(explicit)
    from libraries.curobo.mode import get_mode
    return get_mode() == 'gpu'


def run(command_file, *, catalog=None, scene_file=None, backend_name='mujoco',
        output_dir=None, viewer=False, collision_probe=False,
        object_library_url=None, start_object_library=False, show_collision_geometry=False,
        collision_model=None, gpu=None, pts_estimate=False):
    if collision_model not in (None, 'proxy', 'precise'):
        raise ValueError('collision_model_invalid')
    output = output_dir if output_dir is not None else _default_output_dir(command_file)
    with output_lock(output), command_timing_scope():
        mode_source = 'daemon' if gpu is None else 'explicit'
        gpu = _default_gpu_mode(gpu)
        print(f"planning_mode|backend={'gpu' if gpu else 'cpu'}|source={mode_source}", flush=True)
        return _run(command_file, catalog=catalog, scene_file=scene_file, backend_name=backend_name,
                    output_dir=output, viewer=viewer, collision_probe=collision_probe,
                    object_library_url=object_library_url, start_object_library=start_object_library,
                    show_collision_geometry=show_collision_geometry, collision_model=collision_model, gpu=gpu,
                    pts_estimate=pts_estimate)


def _scene_coordinator(scene_path, catalog):
    asset_root = ROOT / 'services' / 'object_library_server' / 'data'
    if catalog:
        # The integration catalog may select a matching local OLS revision.
        catalog_path = Path(catalog).resolve()
        configured_root = json.loads(catalog_path.read_text(encoding='utf-8')).get('asset_root')
        if configured_root:
            asset_root = (catalog_path.parent / configured_root).resolve()
    return SceneResourceCoordinator(
        scene_file=scene_path,
        asset_root=asset_root,
    )


def _run(command_file, *, catalog=None, scene_file=None, backend_name='mujoco',
         output_dir=None, viewer=False, collision_probe=False,
         object_library_url=None, start_object_library=False, show_collision_geometry=False,
         collision_model=None, gpu=None, step_recorder=None, pts_estimate=False, scene_arm='arm1'):
    from libraries.eaik import load_urdf
    from collision import SimPlatformFCLCollisionChecker
    from planning.trajectory.time_parameterization import prepare_continuous_trajectory
    from services.object_library import ObjectLibraryClient, LocalObjectLibraryService, ObjectLibraryError
    from skills.atomic_skill.runner import TaskSkillExecutor
    from demo.interaction.object_library import apply_ols_friction, scene_object_by_id, model_id_for

    run_started = perf_counter()
    task = json.loads(Path(command_file).read_text(encoding='utf-8'))
    from demo.interaction.visual_targets import (
        infer_command_point_types, infer_command_place_cycles, infer_command_place_parameters,
        infer_visual_targets)
    commands = task.get('commands')
    if not isinstance(commands, list) or not commands:
        raise ValueError('commands must be a non-empty array')
    from skills.task_skill import Close, PickUp, PlaceOn, expand_tasks
    commands, handle_tasks, phase_tasks, transfer_tasks = expand_tasks(commands)
    return_places = {task.pickup_id: task for task in phase_tasks.values()
                     if isinstance(task, PlaceOn) and task.pickup_id}
    transfer_steps = {step: task for task in transfer_tasks.values() for step in task.step_indices}
    console = _TaskConsole(task['commands'], commands, {**phase_tasks, **handle_tasks, **transfer_steps})
    visual_estimates = infer_visual_targets(commands)
    visual_command_point_types = infer_command_point_types(commands)
    visual_place_cycles = infer_command_place_cycles(commands)
    visual_place_parameters = infer_command_place_parameters(commands)
    if output_dir is None:
        output_dir = _default_output_dir(command_file)
    source_scene = scene_file or task.get('scene_file')
    output = prepare_output(output_dir, protected=(command_file, catalog,
        (Path(command_file).parent / source_scene) if source_scene else None))
    report = {'request_id': task.get('request_id'), 'success': False, 'steps': [],
              'execution_started': False,
              'collision_policy': 'planning_only', 'planning_backend': 'gpu' if gpu else 'cpu', 'timing_s': {}}
    timing = report['timing_s']
    if pts_estimate:
        report['pose_estimator'] = 'pts_estimate'
    if scene_file is None:
        scene_file = task.get('scene_file')
    if scene_file:
        scene_path = (Path(command_file).parent / scene_file).resolve()
        coordinator = _scene_coordinator(scene_path, catalog)
    else:
        coordinator = SceneResourceCoordinator(catalog)
    backend = checker = None
    curobo_action = None
    from execution.runtime.state import TargetBlackboard
    blackboard = TargetBlackboard()
    sync = SceneStateSynchronizer(blackboard=blackboard)
    local_service = resolver = None
    stage = 'validation'
    frame_index = 0
    active_command = None
    active_step_logged = True
    active_target_name = None
    row = None
    if scene_file and step_recorder is None:
        authored = json.loads(scene_path.read_text(encoding='utf-8'))
        if authored.get('scene_config', {}).get('arm_count') == 2:
            from demo.dual_arm import run_dual
            return run_dual(task, authored, output, catalog=catalog, backend_name=backend_name,
                            viewer=viewer or show_collision_geometry, collision_probe=collision_probe,
                            object_library_url=object_library_url, start_object_library=start_object_library,
                            collision_model=collision_model, gpu=gpu, pts_estimate=pts_estimate)
    try:
        resources = coordinator.resolve({**task, 'commands': commands}, backend_name)
        if collision_model is not None:
            # Explicit execution-only selection of two supported collision
            # representations. Never change the authored Scene or safety policy.
            resources.scene['planning_collision_proxy']['enabled'] = collision_model == 'proxy'
        report['collision_model'] = ('proxy' if resources.scene['planning_collision_proxy']['enabled'] else 'precise')
        report['collision_backend'] = 'simplatform_fcl'
        report['collision_engine'] = 'fcl'
        for item in visual_estimates:
            scene_object_by_id(resources.scene, item['target_id'])
        report['effective_defaults'] = {
            'motion': {key: resources.scene['move_defaults']['constraints'][key]
                       for key in ('velocity_scale', 'acceleration_scale')},
            'trajectory': dict(resources.scene['trajectory']),
        }
        blackboard.register_scene(resources.scene)
        demo_fallback_ignore_collisions = any(
            bool(command.get('parameters', {}).get('demo_ignore_fallback_collisions'))
            for command in commands if isinstance(command, dict)
        )
        seen = set()
        targets = resources.scene.get('named_targets', {})
        object_ids = {str(o['object_id_in_scene']) for o in resources.scene['objects']}
        object_commands = set()
        names = {o['object_name_in_scene'] for o in resources.scene['objects']}
        if collision_probe and 'probe_block' not in names:
            raise ValueError('--collision-probe requires a scene containing probe_block; use the unified_scene_v2 test fixture')
        for command in commands:
            cid = command.get('command_id')
            if not cid or cid in seen:
                raise ValueError('command_id is required and must be unique')
            seen.add(cid)
            skill = command.get('skill_name')
            if skill not in {'move_to', 'lift_up', 'put_down', 'shift_down', 'grasp', 'release', 'approach', 'retreat', 'pick', 'put', 'push', 'pull', 'pour'}:
                raise ValueError(f'This integration runner supports move_to/lift_up/put_down/grasp/release/approach/retreat/pick/put/push/pull/pour: {skill}')
            parameters = command.get('parameters', {})
            target = parameters.get('target')
            if skill == 'pour':
                source_name = parameters.get('source')
                target_name = parameters.get('target')
                names = {o['object_name_in_scene'] for o in resources.scene['objects']}
                if source_name not in names or target_name not in names:
                    raise ValueError('pour source and target must be scene object names')
                continue
            if skill in {'push', 'pull'}:
                # Both commands move the held tool without a scene-object target.
                continue
            if skill in {'approach', 'retreat'}:
                if target is None or target in targets or target in {'end_effector', '__end_effector__'}:
                    raise ValueError(f'{skill} requires an interaction object target')
                model_id_for(scene_object_by_id(resources.scene, target))
                object_commands.add(cid)
                continue
            if skill in {'grasp', 'release'}:
                if 'link' in parameters or 'allow_contact' in parameters:
                    raise ValueError(f'{skill} no longer accepts link or allow_contact')
                grasp_options = parameters.get('grasp')
                if isinstance(grasp_options, dict) and 'mode' in grasp_options:
                    raise ValueError(f'{skill} no longer accepts grasp.mode')
            if skill == 'pick' and parameters.get('link'):
                from demo.interaction.requests import body_name
                body_name(resources, parameters)
            elif skill in {'push', 'pull'} or parameters.get('link'):
                if skill in {'pick', 'put'}:
                    raise ValueError('Mechanisms use move/grasp/push/pull/release, not pick/put retreat sequences')
                from demo.interaction.requests import body_name
                body_name(resources, parameters)
                continue
            if skill in {'pick', 'put'} and (target in targets or target in {'end_effector', '__end_effector__'}):
                raise ValueError(f'{skill} requires an interaction object target')
            if skill in {'move_to', 'pick', 'put'} and target not in targets and target not in {'end_effector', '__end_effector__'}:
                model_id_for(scene_object_by_id(resources.scene, target))
                object_commands.add(cid)
            if skill in {'grasp', 'release'}:
                scene_object_by_id(resources.scene, target)
        # Standalone object motions also resolve a grasp pose.
        for command in commands:
            key = str(command['command_id'])
            if command['command_id'] in object_commands and visual_command_point_types[key] is None:
                visual_command_point_types[key] = 'grasp'
                target = command['parameters']['target']
                if not any(str(item['target_id']) == str(target) and item['point_type'] == 'grasp'
                           for item in visual_estimates):
                    visual_estimates.append({'target_id': target, 'point_type': 'grasp', 'camera_id': 'global'})
        if visual_estimates and backend_name != 'mujoco':
            raise ValueError('Visual estimates require the MuJoCo backend')
        if pts_estimate and visual_estimates:
            stage = 'pts_estimate_initialization'
            from skills.atomic_action.perception.pts_estimate.predictor import create_predictor
            predictor = create_predictor()
            if not callable(predictor):
                raise TypeError('create_predictor() must return a callable pose predictor')
        if object_commands:
            stage = 'object_library_initialization'
            config = resources.scene.get('object_library', {})
            if start_object_library and object_library_url:
                raise ValueError('Choose an external OLS URL or start the local service, not both')
            if start_object_library:
                local_service = LocalObjectLibraryService()
                object_library_url = local_service.url
                # Keep the demo progress display limited to command outcomes.
                local_service.server.RequestHandlerClass.log_message = lambda *_args: None
            client = ObjectLibraryClient(object_library_url or config.get('base_url', 'http://127.0.0.1:8000'),
                                         uid=config.get('uid', 0))
            try:
                apply_ols_friction(resources, client, blackboard)
            except ObjectLibraryError as exc:
                # A scene's default loopback URL is a convenience, not an
                # external-service requirement. If no URL was explicitly
                # supplied and that endpoint is unavailable, start the
                # project-local read-only OLS and retry the same request.
                unavailable = ('WinError 10061' in str(exc)
                               or 'Connection refused' in str(exc)
                               or 'timed out' in str(exc).lower())
                if start_object_library or object_library_url or not unavailable:
                    raise
                local_service = LocalObjectLibraryService()
                object_library_url = local_service.url
                local_service.server.RequestHandlerClass.log_message = lambda *_args: None
                client = ObjectLibraryClient(object_library_url, uid=config.get('uid', 0))
                apply_ols_friction(resources, client, blackboard)
        ref = component(resources.robot_object, 'RobotModelRef')
        stage = 'planning_initialization'
        # Created without importing/constructing MuJoCo; planning does not need runtime geometry.
        kin = load_urdf(resources.robot_urdf, base_link=ref['base_link'], tip_link=ref['tip_link'],
                        tcp_transform=ref.get('tcp_transform'), world_from_base=pose_matrix(resources.robot_object),
                        initial_joints=resources.initial_joints, validation_backend="auto")
        # Load the selected plugin before SimPlatform: its distribution contains
        # a different mujoco.dll. Windows resolves loaded DLL basenames globally.
        backend = ExecutionBackendRegistry().create(backend_name)
        if step_recorder is not None:
            backend.step_recorder = step_recorder
        from demo.collision.grasp_collision import GraspCollisionChecker
        checker_type = GraspCollisionChecker if component(resources.robot_object, 'GripperModel') else SimPlatformFCLCollisionChecker
        checker = checker_type(scene_file=resources.scene_file, scene_data=resources.scene, robot_urdf=resources.robot_urdf,
                                                 initial_joints=resources.initial_joints, asset_root=resources.asset_root)
        start_check = checker.check(resources.initial_joints, safety_distance=0.003)
        if start_check.in_collision:
            raise ValueError(f'Initial state collides: {start_check.contacts}')
        stage = 'execution_initialization'
        # From backend initialization onward, effects cannot be ruled out by
        # the absence of completed commands (settling/gripper startup included).
        report['execution_started'] = True
        if visual_estimates:
            backend.load(resources, output / 'runtime' / backend_name, camera_scene_json=resources.scene_file)
        else:
            backend.load(resources, output / 'runtime' / backend_name)
        if visual_estimates and pts_estimate:
            from demo.interaction.pts_grasp import PointCloudGraspResolver
            resolver = PointCloudGraspResolver(
                client, blackboard, backend, commands=commands, predictor=predictor, arm=scene_arm)
            report['pts_estimates'] = resolver.estimates
        elif visual_estimates:
            from demo.interaction.vlm_grasp import VLMGraspResolver
            resolver = VLMGraspResolver(
                client, blackboard, backend,
                visual_targets=visual_estimates,
                command_point_types=visual_command_point_types,
                command_place_cycles=visual_place_cycles,
                command_place_parameters=visual_place_parameters,
            )
            from demo.interaction.visual_targets import infer_operation_ids, picks_for_push
            resolver.closing_grasps = picks_for_push(commands)
            bindings = infer_operation_ids(commands)
            resolver.operation_ids = bindings
            for cmd in commands:
                params = cmd['parameters']
                if cmd['skill_name'] in {'pick', 'approach'} and params.get('link'):
                    from demo.interaction.requests import body_name
                    body_name(resources, params)
                    key = bindings.get(str(cmd['command_id']), str(cmd['command_id']))
                    if resolver.handle_links.setdefault(key, params['link']) != params['link']:
                        raise ValueError('Approach and pick specify different handle links')
            report['grasp_localization_attempts'] = resolver.grasp_attempts
        if step_recorder is not None:
            # Only the VLM path uses the dual-arm shared batch observation.
            step_recorder.initialized(backend, resolver is not None and not pts_estimate)
        if backend_name == 'mujoco':
            from demo.codegen.trace import ActionLog, PhysicsTrace
            if step_recorder is None:
                backend.action_log = ActionLog(backend, trace=PhysicsTrace(backend.model))
            elif hasattr(step_recorder, 'actions'):
                backend.action_log = ActionLog(backend, worker=step_recorder)
        report['consistency'] = coordinator.validate_consistency(resources, kin, checker, backend)
        if isinstance(checker, GraspCollisionChecker):
            checker.bind_backend(backend)
            backend.gripper_controller = backend.create_gripper_controller()
            from execution.runtime.checkpoint import restore
            restore(backend, (task.get('runtime_context') or {}).get('execution_checkpoint'))
            proxy_config = resources.scene.get('planning_collision_proxy', {})
            if not isinstance(proxy_config, dict) or not isinstance(proxy_config.get('enabled', False), bool):
                raise ValueError('planning_collision_proxy requires an enabled boolean')
            if proxy_config.get('enabled'):
                checker.enable_planning_proxy({k:v for k,v in proxy_config.items() if k != 'enabled'})
            start_check = checker.check(resources.initial_joints, safety_distance=0.003)
            if start_check.in_collision:
                raise ValueError(f'Initial assembled robot collides: {start_check.contacts}')
            if getattr(checker, 'planning_proxy', None) is not None:
                report['planning_collision_proxy'] = checker.planning_proxy.snapshot['planning_proxy']
        if demo_fallback_ignore_collisions:
            checker = DemoCollisionOverrideChecker(checker)
        if viewer or show_collision_geometry:
            backend.open_viewer()
            if show_collision_geometry:
                setter = getattr(backend, 'set_collision_geometry_visible', None)
                if setter is None or not setter(True):
                    raise RuntimeError('--show-collision-geometry requires a MuJoCo viewer backend')
        # A moved obstacle must be detected, even though it was initially safe.
        if collision_probe:
            name = 'probe_block'
            original = backend.get_state()['objects'][name]
            try:
                backend.set_object_pose(name, backend.get_end_effector_pose()['position'])
                sync.sync(backend, kin, checker)
                hit = checker.check(backend.get_joint_positions())
                report['collision_probe'] = {'detected': hit.in_collision, 'contacts': hit.contacts}
                if not hit.in_collision:
                    raise AssertionError('FCL failed to detect deliberately inserted obstacle')
            finally:
                backend.set_object_pose(name, **original)
                sync.sync(backend, kin, checker)
        from skills.atomic_action.motion.move_linear.action import MoveLinearAction
        from skills.atomic_action.motion.move_joint.action import MoveJointAction
        from skills.atomic_action.motion.move_circular.action import MoveCircularAction
        startup_frames = [backend.get_state()]
        if component(resources.robot_object, 'GripperModel'):
            backend.set_frame_callback(startup_frames.append)
            try:
                backend.advance_gripper(1.0)
            finally:
                backend.set_frame_callback(None)
            sync.sync(backend, kin, checker)
        else:
            sync.sync(backend, kin, checker)
        # Register the complete task's scene targets before the first command.
        # Subsequent synchronizations keep their measured poses current.
        blackboard.register_task_targets(commands, resources.scene)
        prime_perception = getattr(resolver, 'prime_task_targets', None)

        def prepare_trajectory(trajectory, request, selection):
            from demo.interaction.command_converter import _deep_merge
            if not trajectory.get('diagnostics', {}).get('gpu_collision_validation'):
                request = _deep_merge(resources.scene['move_defaults'], request)
                timed = prepare_continuous_trajectory(trajectory, request, collision_checker=checker,
                                                     timestep=float(backend.model.opt.timestep), kinematics=kin)
                trajectory.update(timed)
            backend.set_status(f"{report['active_command_id']} | Executing / {report.get('active_substep', 'move')}")

        from planning.planners.curobo import CuroboPlanner
        from libraries.curobo.client import shared_client
        # Keep the isolated GPU worker alive when this module is used as a
        # task runner.  Each subsequent task still sends a fresh runtime scene
        # to worker.prepare(), which updates or rebuilds the planner as needed.
        # The client is closed by the process-wide atexit handler rather than
        # at the end of an individual task.
        curobo_client = shared_client({'persistent_worker': True,
                                       'persistent_worker_autostart': False}) if gpu else None
        curobo_action = CuroboPlanner(
            robot_runtime=backend,
            robot_object_id=resources.robot_object.get('object_id_in_scene'),
            collision_checker=checker,
            client=curobo_client,
            kinematics=kin,
        )
        motion_actions = {
            "linear": MoveLinearAction(robot_runtime=backend, kinematics=kin,
                                       collision_checker=checker, trajectory_callback=prepare_trajectory,
                                       curobo_planner=curobo_action),
            "joint": MoveJointAction(robot_runtime=backend, kinematics=kin,
                                     collision_checker=checker, trajectory_callback=prepare_trajectory,
                                     curobo_planner=curobo_action),
            "circular": MoveCircularAction(robot_runtime=backend, kinematics=kin,
                                           collision_checker=checker, trajectory_callback=prepare_trajectory,
                                           curobo_planner=curobo_action),
        }
        def execute_motion(request):
            # Select the concrete motion action from the request geometry.
            # Merge before action validation inserts its own missing defaults.
            from demo.interaction.command_converter import _deep_merge
            request = _deep_merge(resources.scene['move_defaults'], request)
            sync.sync(backend, kin, checker)
            # Validation applies the same default later, but planner selection
            # happens before action validation. Treat omitted values as auto.
            # CPU auto keeps direct -> RRT. GPU auto uses cuRobo without a CPU
            # fallback; explicit per-request planner choices remain authoritative.
            transfer = transfer_steps.get(active_command['command_id']) if active_command else None
            if transfer is not None:
                phase = transfer.segment_name(active_command['command_id'])
                action = motion_actions[transfer.segments[phase][0]['motion']['path_type']]
                return transfer.run_segment(phase, backend, action)
            handle_task = handle_tasks.get(active_command['command_id']) if active_command else None
            if handle_task is not None and active_command['skill_name'] != 'retreat':
                phase = active_command['skill_name']
                action = motion_actions[handle_task.segments[phase][0]['motion']['path_type']]
                return handle_task.run_segment(phase, task_executor, action, request)
            if _use_curobo(request, gpu=gpu):
                curobo_result = curobo_action.execute(request)
                return curobo_result
            path_type = request.get("motion", {}).get("path_type", "joint")
            action = motion_actions.get(path_type, motion_actions["joint"])
            return action.execute(request)

        def retreat_uses_curobo(params):
            from demo.interaction.command_converter import _deep_merge
            request = params.get('move_request', params.get('request', {}))
            return _use_curobo(_deep_merge(resources.scene['move_defaults'], request), gpu=gpu)

        execute_motion.uses_curobo = retreat_uses_curobo
        execute_motion.plan_gpu_candidate = curobo_action.plan_for_execution

        if gpu and backend_name == 'mujoco' and not collision_probe:
            stage = 'curobo_startup_warmup'
            warmup_started = perf_counter()
            sync.sync(backend, kin, checker)
            current_pose = backend.get_end_effector_pose()
            curobo_action.prepare(request={
                'target': {'type': 'pose', 'frame': 'world', 'position': current_pose['position'].tolist()},
                'constraints': {'safety_distance': .003},
            })
            timing['gpu_warmup'] = perf_counter() - warmup_started
            print(f"timing|curobo_startup_warmup={timing['gpu_warmup']:.3f}s", flush=True)

        if resolver is not None:
            # A global camera observation is deliberately taken from the
            # configured home posture.  This is a real, collision-checked
            # motion, not a state mutation: if it cannot be planned or
            # executed we must not run perception through an occluded view.
            from demo.interaction.visual_targets import infer_operation_ids
            home_request = _global_perception_home_request(resources)
            current_joints = np.asarray(backend.get_joint_positions(), dtype=float)
            target = home_request.get('target', {})
            if target.get('type') == 'joint':
                home_joints = np.asarray(target.get('joint_positions', ()), dtype=float)
            else:
                home_joints = None
            already_home = (home_joints is not None and home_joints.shape == current_joints.shape
                            and np.allclose(current_joints, home_joints, atol=1e-4, rtol=0))
            home_row = {'command_id': 'global_perception_home', 'skill_name': 'move_to'}
            # The normal command loop initializes these fields immediately
            # before planning.  Global-perception home is an internal motion
            # that runs before that loop, but it still uses the same
            # trajectory callback and therefore needs the same context.
            report['active_command_id'] = home_row['command_id']
            report['active_substep'] = 'global_perception_home'
            start_command(home_row['command_id'])
            home_started = perf_counter()
            if already_home:
                home_row.update({'success': True, 'status': 'already_home',
                                 'skipped': True, 'reason': 'robot_already_at_home'})
            else:
                # Global perception's home move is a real motion and must be
                # part of the replay stream.  Previously the normal command
                # recorder was installed only inside the task loop, so this
                # move changed the backend state without emitting intermediate
                # frames; WebEditor then appeared to teleport the arm to home.
                backend.set_frame_callback(startup_frames.append)
                try:
                    home_row.update(execute_motion(home_request))
                finally:
                    backend.set_frame_callback(None)
                home_row['success'] = bool(home_row.get('success'))
            home_row['elapsed_s'] = perf_counter() - home_started
            stamp_command(home_row)
            report['global_perception_home'] = home_row
            if not home_row.get('success'):
                error = home_row.get('error') or {
                    'error_code': 'GLOBAL_PERCEPTION_HOME_FAILED',
                    'error_message': 'Robot could not reach home before global perception.',
                    'failed_stage': 'global_perception_home',
                }
                print(f"error|global_perception_home|{error.get('error_message', error)}", flush=True)
                raise RuntimeError(f"Global perception home move failed: {error}")
            sync.sync(backend, kin, checker)
            report.pop('active_command_id', None)
            report.pop('active_substep', None)
            startup_frames.append(backend.get_state())
        if callable(prime_perception):
            resolver.operation_ids = infer_operation_ids(commands)
            report['global_perception'] = (step_recorder.observe(resolver, commands) if step_recorder is not None
                                           else _run_global_perception(resolver, commands, resources))
            observation = report['global_perception']
            if observation.get('status') == 'failed':
                reason = observation.get('reason') or ', '.join(
                    f"{key} ({item['target']})" for key, item in observation['missing'].items())
                raise ValueError(f'起始全局感知未完成：{reason}')
        timing['setup_including_perception'] = perf_counter() - run_started
        def write_task_frame(command_id, substep, frame_state):
            nonlocal frame_index
            blackboard.observe(frame_state)
            frames.write(json.dumps({'frame_index': frame_index, 'command_id': command_id,
                                      'substep': substep, **frame_state}, default=serializable) + '\n')
            frame_index += 1

        task_executor = TaskSkillExecutor(
            resources=resources, backend=backend, kinematics=kin, checker=checker,
            synchronizer=sync, resolver=resolver, execute_motion=execute_motion,
            report=report, write_frame=write_task_frame)
        with (output / 'trajectories/frames.jsonl').open('w', encoding='utf-8') as frames:
            for frame_state in startup_frames:
                write_task_frame('setup', 'initial_state', frame_state)
            from demo.interaction.grasp_recovery import holding_payload, recovery_target, recover_payload
            recovery_history = {}
            recovery_attempts = 0
            pour_started = None
            retry_planning_s = 0.
            index = 0
            while index < len(commands):
                index += 1
                command = commands[index - 1]
                command_started = perf_counter()
                if getattr(backend, 'action_log', None) is not None:
                    backend.action_log.command_id = command['command_id']
                if step_recorder is not None:
                    _, parent, owner = console.groups[command['command_id']]
                    starts_placement = (isinstance(owner, PlaceOn) and owner.pickup_id
                                        and command['command_id'] == owner.steps[0]['command_id'])
                    step_recorder.start(parent['command_id'], command,
                                        placement_backend=backend if starts_placement else None)
                    group_end = owner is None or command['command_id'] == owner.steps[-1]['command_id']
                    if command['skill_name'] == 'pour' and command['parameters'].get('target_pose_from'):
                        if pour_started is None:
                            pour_started = perf_counter()
                        restore_pour = step_recorder.pour_checkpoint(backend)
                        frame_offset, first_frame = frames.tell(), frame_index
                start_command(command['command_id'])
                active_command = command
                active_step_logged = False
                row = None
                active_target_name = None
                active_target_name = command_target_name(command, resources.scene)
                report['active_command_id'] = command['command_id']
                console.start(command, resources.scene)
                backend.set_status(f"{command['command_id']} | Planning / {command['skill_name']}")
                stage = 'state_sync'
                with sync.command_state(backend, kin, checker) as state:
                    # Every command has a recorder, even when a new skill does
                    # not install its own phase-specific callback.
                    report['active_substep'] = command['skill_name']
                    backend.set_frame_callback(lambda frame_state: write_task_frame(
                        command['command_id'], report['active_substep'], frame_state))
                    row = {'command_id': command['command_id'], 'skill_name': command['skill_name']}
                    phase_task = phase_tasks.get(command['command_id'])
                    task_executor.transfer_task = transfer_steps.get(command['command_id'])
                    place = return_places.get(command['command_id'].rsplit('.', 1)[0])
                    if isinstance(phase_task, PickUp) and place and command['skill_name'] == 'approach':
                        place.object_name = active_target_name
                        place.original_pose = dict(state['objects'][active_target_name])
                    backend.approach_candidate_cost = None
                    parameters = command['parameters']
                    mechanism = command['skill_name'] not in {'push', 'pull'} and bool(parameters.get('link'))
                    backend.contact_target = None
                    backend.contact_target_object_id = None
                    backend.grasp_motion_phase = False
                    if mechanism and command['skill_name'] != 'pick':
                        from demo.interaction.requests import body_name
                        backend.contact_target = body_name(resources, parameters) if parameters.get('allow_contact') else None
                    elif command['skill_name'] == 'pick':
                        # Pick permits gripper contact with its selected object
                        # throughout motion and closure. Other scene contacts
                        # remain subject to the normal collision policy.
                        backend.contact_target = active_target_name
                        backend.contact_target_object_id = parameters.get('target')
                    if command['skill_name'] in {'push', 'pull'}:
                        stage = 'pull_push'
                        from skills.atomic_skill.pull import CommandPullExecutor
                        from skills.atomic_skill.push import CommandPushExecutor
                        executor_type = CommandPullExecutor if command['skill_name'] == 'pull' else CommandPushExecutor
                        orchestrator = executor_type(
                            resources=resources, backend=backend, kinematics=kin,
                            synchronizer=sync, checker=checker,
                            execute_motion=execute_motion, push_pull_skill=None,
                            grasper=task_executor.grasper, releaser=task_executor.releaser)
                        result = orchestrator.execute(parameters)
                        row.update(result)
                        sync.sync(backend,kin,checker)
                        from execution.runtime.grasp_verification import verify_command_grasp
                        verify_command_grasp(backend, row)
                    elif command['skill_name'] in {'move_to', 'lift_up', 'put_down', 'shift_down', 'grasp', 'release', 'approach', 'retreat', 'pick', 'put', 'pour'}:
                        try:
                            handle_task = handle_tasks.get(command['command_id'])
                            if handle_task and command['skill_name'] == 'approach':
                                task_executor.stage = f"{type(handle_task).__name__.lower()}_planning"
                                planning_started = perf_counter()
                                try:
                                    if isinstance(handle_task, Close):
                                        progress_path = output / 'metrics' / 'close_search.log'
                                        progress_path.parent.mkdir(parents=True, exist_ok=True)
                                        with progress_path.open('a', encoding='utf-8') as progress:
                                            handle_task.plan(task_executor, command, state, progress_log=progress)
                                    else:
                                        handle_task.plan(task_executor, command, state)
                                finally:
                                    row['target_preparation_s'] = perf_counter() - planning_started
                                task_executor.stage = 'approach'
                                if 'approach' not in handle_task.segments:
                                    row.update(success=True, status='skipped', skipped=True,
                                               reason='pick_planned_from_current_joints',
                                               target_resolution=handle_task.resolved, substeps=[])
                                else:
                                    request = handle_task.segments['approach'][0]
                                    result = execute_motion(request)
                                    result.get('execution_result', {}).pop('frames', None)
                                    row.update(result, target_resolution=handle_task.resolved,
                                               substeps=[{'phase': 'approach', 'request': request, **result}])
                            elif handle_task and command['skill_name'] == 'pick':
                                task_executor.execute(command, index, state, row,
                                    prepared_pick=(handle_task.resolved, handle_task.segments['pick'][0]))
                            elif handle_task and command['skill_name'] == 'retreat':
                                from skills.atomic_skill.retreat import retreat_contact_policy
                                from planning.common.errors import PlanningError
                                task_executor.stage = 'retreat'
                                request, timed = handle_task.segments['retreat']
                                path_type = request['motion']['path_type']
                                distance = timed['diagnostics']['retreat_distance_m']
                                row['planned_retreat_distance_m'] = distance
                                before = backend.physics_steps
                                try:
                                    with retreat_contact_policy(checker, linear=path_type == 'linear'):
                                        result = handle_task.run_segment('retreat', task_executor,
                                                                         motion_actions[path_type])
                                except PlanningError as exc:
                                    if backend.physics_steps != before:
                                        raise
                                    # Release or an early stroke completion can shift the start.
                                    # Use the normal retreat search from the actual released scene.
                                    row['retreat_replan_reason'] = str(exc)
                                    retry = dict(command, parameters=dict(command['parameters'],
                                                                          _preferred_distance_m=distance))
                                    task_executor.execute(retry, index, state, row)
                                else:
                                    result['execution_result'].pop('frames', None)
                                    row.update(result, successful_distance_m=distance)
                            elif isinstance(phase_task, PlaceOn) and phase_task.pickup_id and command['skill_name'] == 'move_to':
                                phase_task.return_motion(task_executor, command, row)
                            elif task_executor.transfer_task is not None:
                                task_executor.execute(command, index, state, row)
                            elif isinstance(phase_task, PickUp) and command['skill_name'] in {'approach', 'pick'}:
                                task_executor.execute(command, index, state, row,
                                    candidate_validator=phase_task.lift_validator(kin))
                            elif (isinstance(phase_task, PlaceOn) and task_executor.transfer_task is None
                                  and command['skill_name'] in {'approach', 'put'}):
                                task_executor.execute(command, index, state, row,
                                    candidate_validator=phase_task.descent_validator(resources, kin, checker,
                                        start=state['joints'] if command['skill_name'] == 'put' else None))
                            else:
                                task_executor.execute(command, index, state, row)
                        except Exception as exc:
                            stage = task_executor.stage
                            row.update(success=False, status='error')
                            row['error'] = error_from_exception(exc, stage=stage, existing=row.get('error'))
                        clear_detach = getattr(checker, 'clear_detach_contacts', None)
                        if callable(clear_detach):
                            clear_detach()
                        stage = task_executor.stage
                name = recovery_target(command, row, active_target_name)
                if name:
                    obj = next((obj for obj in resources.scene['objects']
                                if obj['object_name_in_scene'] == name), None)
                    if obj is not None:
                        console.failed(command, active_target_name)
                        target = obj['object_id_in_scene']
                        previous_pick = command if command['skill_name'] == 'pick' else next(
                            (cmd for cmd in reversed(commands[:index]) if cmd['skill_name'] == 'pick'
                             and str(cmd['parameters']['target']) == str(target)), None)
                        pick = previous_pick['parameters'] if previous_pick else {'target': target}
                        pickup = phase_tasks.get(previous_pick['command_id']) if previous_pick else None
                        distance = pickup.distance if isinstance(pickup, PickUp) else .05
                        if command['skill_name'] in {'lift_up', 'pick'}:
                            distance = 0.

                        recovered_grasp = None
                        pickup_transfer = (transfer_tasks.get(pickup.steps[0]['command_id'])
                                           if isinstance(pickup, PickUp) else None)

                        def recovery_action(step):
                            nonlocal active_command
                            nonlocal recovered_grasp
                            active_command = step
                            backend.contact_target = name if step['skill_name'] == 'pick' else None
                            backend.contact_target_object_id = target if backend.contact_target else None
                            backend.grasp_motion_phase = False
                            backend.approach_candidate_cost = None
                            subrow = dict(command_id=step['command_id'], skill_name=step['skill_name'])
                            phase = {'approach': 0, 'pick': 1, 'lift_up': 2}.get(step['skill_name'])
                            transfer = pickup_transfer if phase is not None else None
                            previous_task = task_executor.transfer_task
                            with sync.command_state(backend, kin, checker) as fresh:
                                try:
                                    if transfer:
                                        transfer.step_indices[step['command_id']] = phase
                                        transfer_steps[step['command_id']] = transfer
                                        task_executor.transfer_task = transfer
                                    retry_grasp = step['skill_name'] in {'approach', 'pick'}
                                    validator = pickup.lift_validator(kin) if retry_grasp and isinstance(pickup, PickUp) and not transfer else None
                                    result = task_executor.execute(step, index, fresh, subrow, candidate_validator=validator)
                                    if step['skill_name'] == 'pick' and result.get('success'):
                                        recovered_grasp = result['grasp_result']
                                    return result
                                except Exception as exc:
                                    subrow.update(success=False, error=error_from_exception(
                                        exc, stage=task_executor.stage, existing=subrow.get('error')))
                                    return subrow
                                finally:
                                    if console.owner:
                                        console.account(subrow)
                                    if transfer:
                                        del transfer.step_indices[step['command_id']], transfer_steps[step['command_id']]
                                        task_executor.transfer_task = previous_task
                                    clear = getattr(checker, 'clear_detach_contacts', None)
                                    if callable(clear):
                                        clear()

                        def sense(prefix, target):
                            blackboard.clear_visual_grasp(name)
                            for phase in ('sense', 'approach', 'pick'):
                                resolver.operation_ids[prefix + '.' + phase] = prefix
                            resolver.set_command_context(prefix + '.sense')
                            resolver.resolve(target, resources, sync.sync(backend, kin, checker))

                        def held(expected):
                            return holding_payload(backend.gripper_controller, expected)

                        selection = (row.get('target_resolution') or {}).get('selected', {})
                        side_pick_failed = (command['skill_name'] == 'pick'
                                            and selection.get('pose_source') == 'aabb_center_side'
                                            and (row.get('error') or {}).get('error_code') == 'GRASP_NOT_CONFIRMED'
                                            and str(target) in task_executor._interaction_history)
                        try:
                            recovery_attempts, actions, failure = recover_payload(name, pick, distance,
                                recovery_attempts + 1, recovery_action, sense, held, command['command_id'],
                                retreat_after_release=side_pick_failed,
                                on_attempt=lambda n: print(f"recovery: {command['skill_name']}.recovery{n}", flush=True))
                        finally:
                            active_command = command
                        recovery_history.setdefault(command['command_id'], []).append(
                            dict(loss=row.get('error'), actions=actions))
                        if failure:
                            row.update(success=False, status='error', error=failure)
                        elif command['skill_name'] == 'pick':
                            row.update(success=True, status='completed', error=None, grasp_result=recovered_grasp)
                        else:
                            # Returning home invalidates the place prepoint. Rebuild it before descent.
                            if console.owner:
                                console.account(row)
                            index -= 1
                            if (command['skill_name'] == 'put' and index > 0
                                    and commands[index - 1]['skill_name'] == 'approach'
                                    and commands[index - 1]['parameters']['target'] == command['parameters']['target']):
                                index -= 1
                            continue
                if command['command_id'] in recovery_history:
                    row['grasp_recovery'] = recovery_history[command['command_id']]
                if row.get('success') and command['skill_name'] in {'put', 'release'}:
                    recovery_attempts = 0
                if place and isinstance(phase_task, PickUp) and row.get('success'):
                    if command['skill_name'] == 'lift_up':
                        place.lift_joints = backend.get_joint_positions().tolist()
                    elif command['skill_name'] == 'approach':
                        place.pregrasp_joints = backend.get_joint_positions().tolist()
                display_status = row.get('status')
                display_error = row.get('error')
                # Temporary best-effort mode: preserve the original suspend
                # evidence, but let the command sequence continue. This is
                # intentionally scoped to suspend; ordinary execution errors
                # still stop the task.
                if row.get('status') == 'suspend':
                    row['continued_after_suspend'] = True
                    row['suspend_status'] = row.get('status')
                    row['suspend_error'] = row.get('error')
                    row['success'] = True
                    row['status'] = 'success'
                    row['completion'] = 'partial'
                row['wall_s'] = perf_counter() - command_started
                if retry_planning_s:
                    row['retry_planning_s'] = retry_planning_s
                if step_recorder is not None and group_end:
                    decision = step_recorder.completed(backend, row)
                    if isinstance(decision, dict):
                        retry_planning_s = _command_planning_time(row)
                        restore_pour()
                        # The discarded preview advanced the measurement clock.
                        # Let the next command sync observe the restored state.
                        blackboard.simulation_time = float(backend.data.time)
                        frames.seek(frame_offset)
                        frames.truncate()
                        frame_index = first_frame
                        commands[index - 1] = dict(command, parameters=dict(
                            command['parameters'], gripper_configuration=decision['gripper_configuration']))
                        index -= 1
                        continue
                    if pour_started is not None:
                        row['wall_s'] = perf_counter() - pour_started
                        pour_started = None
                        retry_planning_s = 0.
                _write_command_planning_timing(output, index, row)
                report['steps'].append(row)
                _write_command_report(output, index, row)
                console.finish(command, row, active_target_name, display_error, stage, display_status)
                if (step_recorder is not None and command['skill_name'] == 'pour'
                        and command['parameters'].get('target_pose_from') and row.get('success')):
                    step_recorder.pour_completed()
                active_step_logged = True
                if not row.get('success'):
                    report.update(final_state=backend.get_state(), frame_count=frame_index,
                                  physics_steps=backend.physics_steps)
                    stage = (row.get('error') or {}).get('failed_stage', stage)
                    raise RuntimeError(f"Step failed: {row.get('error')}")
        report.update(success=True, status='success', final_state=backend.get_state(), frame_count=frame_index,
                      collision_cache_stats=dict(checker.cache_stats),
                      path_validation_cache_stats=dict(getattr(checker, 'path_validation_cache_stats', {})),
                      planning_cache_stats=dict(getattr(checker, 'planning_cache_totals', {})),
                      physics_steps=backend.physics_steps, execution_backend=backend_name,
                      viewer_sync_count=getattr(backend, 'viewer_sync_count', 0))
        backend.set_status('Completed')
    except Exception as exc:
        report.update(success=False, status='error')
        if active_command is not None and not active_step_logged:
            error = error_from_exception(exc, stage=stage, existing=row.get('error') if row else None)
            if row is None:
                row = {'command_id': active_command.get('command_id'),
                       'skill_name': active_command.get('skill_name')}
            row['success'] = False
            if row.get('status') == 'success':
                row['status'] = 'error'
            row.setdefault('error', error)
            row['wall_s'] = perf_counter() - command_started
            _write_command_planning_timing(output, index, row)
            _write_command_report(output, index, row)
            if not any(step.get('command_id') == active_command.get('command_id')
                       for step in report['steps']):
                report['steps'].append(row)
            console.finish(active_command, row, active_target_name, error, stage, row.get('status'))
            active_step_logged = True
        elif active_command is None:
            initial_error = error_from_exception(exc, stage=stage)
            category, cause = user_error(initial_error, stage=stage,
                fallback='初始化失败，请检查场景和设备配置。')
            cause = cause.replace('|', '｜')
            print(f"error|{category}|{cause}", flush=True)
        report['error'] = {'stage': stage, 'message': str(exc), 'type': type(exc).__name__}
        report['error'].update(error_from_exception(
            exc, stage=stage, existing=row.get('error') if row else None))
    finally:
        export_started = perf_counter()
        try:
            if curobo_action is not None:
                curobo_action.close()
            if backend is not None and hasattr(backend, 'data'):
                final_state = None
                try:
                    final_state = backend.get_state()
                    from execution.runtime.checkpoint import capture
                    final_state['execution_checkpoint'] = capture(backend, task['request_id'])
                    blackboard.observe(final_state)
                    report['final_state'] = final_state
                    from execution.output.trajectory_export import append_final_frame
                    frame_index = append_final_frame(output / 'trajectories/frames.jsonl',
                                                     final_state, frame_index)
                    report['frame_count'] = frame_index
                except Exception as state_error:
                    # A stale earlier snapshot must not certify an interrupted run.
                    report.pop('final_state', None)
                    report['state_capture_error'] = str(state_error)
                np.savez_compressed(output / 'snapshots/final_state.npz', qpos=backend.data.qpos, qvel=backend.data.qvel,
                                    ctrl=backend.data.ctrl, eq_active=backend.data.eq_active,
                                    eq_data=backend.model.eq_data, time=float(backend.data.time))
                try:
                    from demo.final_scene import final_scene
                    if final_state is None:
                        raise ValueError('Fresh final state unavailable; scene export refused')
                    authored_scene = json.loads(Path(resources.scene_file).read_text(encoding='utf-8'))
                    _write_json(output / 'snapshots/final_scene.json', final_scene(authored_scene, backend, final_state))
                    report['final_scene_file'] = 'snapshots/final_scene.json'
                except Exception as exc:
                    report['final_scene_export_error'] = str(exc)
            if backend is not None and 'resources' in locals() and (output / 'trajectories/frames.jsonl').exists():
                try:
                    from execution.output.trajectory_export import write_traj_from_jsonl
                    trajectory_scene = resources.scene
                    # The runtime scene fuses the attached gripper into the
                    # robot for MuJoCo. WebEditor still has a separate
                    # RobotAttachment object, so restore that object in the
                    # exported scene to drive its URDF finger joint.
                    source_scene = json.loads(Path(resources.scene_file).read_text(encoding='utf-8'))
                    existing_ids = {int(obj['object_id_in_scene']) for obj in trajectory_scene.get('objects', ())}
                    attachments = [obj for obj in source_scene.get('objects', ())
                                   if any(component.get('component_type') == 'RobotAttachment'
                                          for component in obj.get('components', ())) and
                                   int(obj['object_id_in_scene']) not in existing_ids]
                    if attachments:
                        trajectory_scene = dict(trajectory_scene)
                        trajectory_scene['objects'] = [*trajectory_scene.get('objects', ()), *attachments]
                    traj_path = write_traj_from_jsonl(
                        output / 'trajectories/execution.traj', trajectory_scene, output / 'trajectories/frames.jsonl',
                        initial_joints=resources.initial_joints)
                    report['trajectory_file'] = str(traj_path)
                except Exception as exc:
                    report['trajectory_export_error'] = str(exc)
            blackboard_path = output / 'snapshots/blackboard.json'
            blackboard_path.write_text(json.dumps(blackboard.snapshot(), indent=2, default=serializable), encoding='utf-8')
            report['blackboard_file'] = str(blackboard_path)
            report['allowed_carrying_contacts'] = list(getattr(checker, 'carrying_contact_log', {}).values())
            if 'final_state' in report:
                _write_json(output / 'snapshots/state.json', report['final_state'])
            if report['success'] and step_recorder is None and backend_name == 'mujoco':
                from demo.codegen import export_run
                export_run(output, report, task, resources.scene_file, backend.action_log.trace,
                           backend.model, backend.data, backend.scene_path,
                           cameras=bool(visual_estimates), catalog=catalog, gpu=gpu,
                           collision_model=collision_model, pts_estimate=pts_estimate)
            timing['finalize_outputs'] = perf_counter() - export_started
            timing['control_run'] = perf_counter() - run_started
            _write_json(output / 'summary.json', summary_view(report))
            if (viewer or show_collision_geometry) and backend is not None and getattr(backend, 'viewer', None) is not None:
                label = 'Suspended' if report.get('status') == 'suspend' else ('Completed' if report.get('success') else 'Failed')
                backend.set_status(label + ' | Close window to exit')
                backend.wait_for_viewer_close()
        finally:
            if backend is not None:
                backend.close()
            if checker is not None:
                checker.close()
            if local_service is not None:
                local_service.close()
    return report


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--commands', type=Path,
                        default=ROOT / 'requests/commands.001/commands.001.json')
    parser.add_argument('--catalog', type=Path, default=None,
                        help='Legacy scene catalog; new requests use scene_file in the task')
    parser.add_argument('--backend', default='mujoco')
    parser.add_argument('--collision-model', choices=('proxy', 'precise'), default=None,
                        help='Explicit collision representation; precise retains the original full geometry checker')
    parser.add_argument('--library', type=Path, default=DEFAULT_SIMPLATFORM_LIBRARY,
                        help='SimPlatform native collision library (platform-dependent default)')
    parser.add_argument('--output', type=Path, default=None,
                        help='输出目录（默认：对应 commands.xxx/output）')
    parser.add_argument('--viewer', action='store_true')
    parser.add_argument('--pts-estimate', action='store_true',
                        help='用 pts_estimate 预测抓放位姿并执行原任务，不回退到 VLM')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--gpu', dest='gpu', action='store_true',
                      help='Route auto motion requests to cuRobo')
    mode.add_argument('--cpu', dest='gpu', action='store_false',
                      help='Force CPU planning for this task')
    parser.set_defaults(gpu=None)
    parser.add_argument('--show-collision-geometry', action='store_true',
                        help='显示 MuJoCo 碰撞几何（自动打开 viewer）')
    parser.add_argument('--object-library-url', help='Existing OLS service URL')
    parser.add_argument('--start-object-library', action='store_true', help='Start project OLS on a free loopback port for this task')
    parser.add_argument('--collision-probe', action='store_true', help='Test-only: insert and restore probe_block at the TCP before execution')
    args = parser.parse_args()
    args.commands = _resolve_command_file(args.commands)
    if not args.commands.is_file():
        parser.error(f'commands file not found: {args.commands}')
    if args.catalog is not None and not args.catalog.is_file():
        parser.error(f'catalog file not found: {args.catalog}')
    library = args.library.expanduser().resolve()
    if not library.is_file():
        parser.error(f'SimPlatform DLL not found: {library}')
    os.environ['SIM_PLATFORM_LIBRARY'] = str(library)
    result = run(args.commands, catalog=args.catalog, backend_name=args.backend, output_dir=args.output,
                 viewer=args.viewer, collision_probe=args.collision_probe,
                 object_library_url=args.object_library_url, start_object_library=args.start_object_library,
                 show_collision_geometry=args.show_collision_geometry, collision_model=args.collision_model,
                 gpu=args.gpu, pts_estimate=args.pts_estimate)
    raise SystemExit(0 if result['success'] else 2 if result.get('status') == 'suspend' else 1)


if __name__ == '__main__':
    main()
