"""Single primitive release operation."""
from __future__ import annotations
from typing import Any, Mapping


class ReleaseAction:
    """Open the gripper without post-action validation."""
    def __init__(self, config: Mapping[str, Any] | None = None, *, robot_runtime: Any = None) -> None:
        self.config = config or {}; self.robot_runtime = robot_runtime
    def execute(self, request: Mapping[str, Any]):
        runtime = self.robot_runtime
        if runtime is None: raise RuntimeError('A robot runtime is required.')
        controller = getattr(runtime, 'gripper_controller', None)
        if controller is None:
            from execution.backends.mujoco.actuator_gripper import MujocoGripperController
            controller = MujocoGripperController(runtime); runtime.gripper_controller = controller
        release = request.get('release', {}); params = request.get('strategy_params', {})
        if release.get('operation', 'release') != 'verify_only':
            from execution.config import gripper_settings
            speeds = gripper_settings(params)
            open_width = params['open_width'] if 'open_width' in params else controller.maximum_width
            log = getattr(runtime, 'action_log', None)
            if log is not None:
                log.mark(runtime, 'release', open_width=float(open_width))
            controller.open(float(open_width), speed=float(speeds['open_speed']), timeout=float(request.get('constraints', {}).get('timeout', 30.0)))
        return {'success': True, 'status': 'completed', 'selection': {'release_strategy': 'default_release'}, 'release_result': {'holding': False}, 'error': None}

