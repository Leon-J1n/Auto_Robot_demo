"""Shared defaults, loaded from the project config independently of cwd."""
from copy import deepcopy
import json
import math
from pathlib import Path


DEFAULT_MAX_JOINT_STEP_RAD = 10.0
GLOBAL_CONFIG_PATH = Path(__file__).resolve().parents[1] / 'config' / 'global.json'
_KEYS = {'motion': {'velocity_scale', 'acceleration_scale'},
         'execution': {'joint_tolerance_rad'},
         'trajectory': {'fps', 'pause_seconds'},
         'planning': {'ik_validation', 'collision_validation', 'collision_free', 'linear_sampling'},
         'gripper': {'open_speed', 'close_speed', 'grasp_force', 'hold_force', 'maximum_force'}}
_PLANNING_KEYS = {
    'ik_validation': {'position_tolerance_m', 'orientation_tolerance_rad', 'max_joint_step_rad'},
    'collision_validation': {'resolution_rad'},
    'collision_free': {'rrt_resolution_rad'},
    'linear_sampling': {'cartesian_step_m', 'joint_step_rad'},
}


def validate_config(config, *, partial=False):
    if not isinstance(config, dict) or set(config) - set(_KEYS):
        raise ValueError('Config requires motion and trajectory objects')
    for section, keys in _KEYS.items():
        if partial and section not in config:
            continue
        values = config.get(section)
        if not isinstance(values, dict) or set(values) - keys or (not partial and set(values) != keys):
            raise ValueError(f'Invalid {section} config keys; expected {sorted(keys)}')
        if section == 'planning':
            for key, nested in values.items():
                expected = _PLANNING_KEYS[key]
                if not isinstance(nested, dict) or set(nested) - expected or (not partial and set(nested) != expected):
                    raise ValueError(f'Invalid planning.{key} config keys; expected {sorted(expected)}')
                for nested_key, value in nested.items():
                    if (isinstance(value, bool) or not isinstance(value, (float, int))
                            or not math.isfinite(value) or value <= 0):
                        raise ValueError(f'planning.{key}.{nested_key} must be finite and positive')
            continue
        for key, value in values.items():
            if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
                raise ValueError(f'{section}.{key} must be finite numeric data')
            if section == 'motion' and not 0.01 <= value <= 1.0:
                raise ValueError(f'motion.{key} must be between 0.01 and 1.0')
            if key == 'fps' and (value != int(value) or value <= 0):
                raise ValueError('trajectory.fps must be a positive integer')
            if key == 'pause_seconds' and value < 0:
                raise ValueError('trajectory.pause_seconds must be nonnegative')
            if section in ('gripper', 'execution') and value <= 0:
                raise ValueError(f'{section}.{key} must be positive')
    return deepcopy(config)


def load_global_config():
    # Do not cache across runs: editing the file takes effect on the next run.
    return validate_config(json.loads(GLOBAL_CONFIG_PATH.read_text(encoding='utf-8')))


def joint_goal_tolerance():
    return load_global_config()['execution']['joint_tolerance_rad']


def ik_joint_step_limit(request):
    limit = load_global_config()['planning']['ik_validation']['max_joint_step_rad']
    return min(float(request.get('strategy_params', {}).get('max_joint_step', limit)), limit)


def cartesian_tolerances(position_m=None, orientation_rad=None):
    """Return motion accuracy limits in SI units; a request may tighten either limit."""
    limits = load_global_config()['planning']['ik_validation']
    position = limits['position_tolerance_m']
    orientation = limits['orientation_tolerance_rad']
    return (position if position_m is None else min(float(position_m), position),
            orientation if orientation_rad is None else min(float(orientation_rad), orientation))


def trajectory_settings(scene=None, *, fps=None, pause_seconds=None):
    values = dict((scene or {}).get('trajectory', {}))
    if fps is not None:
        values['fps'] = fps
    if pause_seconds is not None:
        values['pause_seconds'] = pause_seconds
    if set(values) < _KEYS['trajectory']:
        values = {**load_global_config()['trajectory'], **values}
    validate_config({'trajectory': values}, partial=True)
    values['fps'] = int(values['fps'])
    return values


def motion_settings(constraints=None):
    values = {key: value for key, value in (constraints or {}).items() if key in _KEYS['motion']}
    if set(values) < _KEYS['motion']:
        values = {**load_global_config()['motion'], **values}
    validate_config({'motion': values}, partial=True)
    return values


def planning_settings(overrides=None):
    """Return global planning defaults with optional nested overrides."""
    values = deepcopy(load_global_config()['planning'])
    for section, nested in (overrides or {}).items():
        if section in values and isinstance(nested, dict):
            values[section].update(nested)
    validate_config({'planning': values}, partial=True)
    return values


def gripper_settings(overrides=None):
    """Return global gripper defaults with optional request-level overrides."""
    allowed = _KEYS['gripper']
    values = {**load_global_config()['gripper'],
              **{key: value for key, value in (overrides or {}).items() if key in allowed}}
    validate_config({'gripper': values}, partial=True)
    return values


def linear_sampling_settings(request=None):
    """Resolve linear planning density; explicit motion parameters take priority."""
    request = request or {}
    defaults = load_global_config()['planning'].get('linear_sampling', {})
    settings = {**defaults, **request.get('planning', {}).get('linear_sampling', {})}
    params = request.get('strategy_params', {})
    step = params.get('cartesian_step', settings.get('cartesian_step_m', 0.02))
    joint_step = settings.get('joint_step_rad', 0.04)
    for name, value, upper in [('cartesian_step', step, 0.1), ('joint_step_rad', joint_step, 0.4)]:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 < value <= upper:
            raise ValueError(f'{name} must be finite, positive and at most {upper}')
    return float(step), float(joint_step)
