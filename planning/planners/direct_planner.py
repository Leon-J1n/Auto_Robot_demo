"""Direct trajectory generation and validation."""

from __future__ import annotations

import time
from typing import Any, Mapping

import numpy as np

from ..common.errors import CollisionPlanningError, PlanningError
from ..constraints.collision_sampling import collision_sampling_settings


class DirectPlanner:
    """Generate and validate the direct trajectory implied by a Path Strategy."""

    planner_id = "direct"

    def __init__(self, config: Mapping[str, Any] | None = None, *, collision_checker: Any = None, joint_limits: Any = None) -> None:
        self.config = config or {}
        self.collision_checker = collision_checker
        self.joint_limits = np.asarray(joint_limits, dtype=float)

    def plan(
        self, path_request: Mapping[str, Any], move_request: Mapping[str, Any], context: Mapping[str, Any],
    ) -> Any:
        proxy = getattr(self.collision_checker, 'planning_proxy', None)
        if proxy is None or not move_request['constraints']['avoid_collision']:
            return self._plan(path_request, move_request, context)
        started = time.perf_counter()
        cache_before = {name: proxy.stats[name] for name in ('builds', 'structure_hits', 'state_refreshes')}
        with proxy.query_scope():
            trajectory = self._plan(path_request, move_request, context)
        elapsed = time.perf_counter() - started
        trajectory['diagnostics']['planning_stages_s']['proxy_state_guards'] = max(0., elapsed-trajectory['planning_time'])
        trajectory['planning_time'] = elapsed
        trajectory['diagnostics']['planning_proxy_cache'] = {
            name: proxy.stats[name] - value for name, value in cache_before.items()}
        return trajectory

    def _plan(
        self,
        path_request: Mapping[str, Any],
        move_request: Mapping[str, Any],
        context: Mapping[str, Any],
    ) -> Any:
        started = time.perf_counter()
        collision_resolution, _ = collision_sampling_settings(move_request)
        source = np.asarray(path_request["joint_waypoints"], dtype=float)
        if source.ndim != 2 or source.shape[1] != len(self.joint_limits) or len(source) < 2:
            raise PlanningError("Path strategy returned an invalid joint path.")
        if not np.all(np.isfinite(source)):
            raise PlanningError("Path contains non-finite joint values.")
        if np.any(source < self.joint_limits[:, 0]) or np.any(source > self.joint_limits[:, 1]):
            raise PlanningError("Path violates joint limits.", code="JOINT_LIMIT_VIOLATION")
        endpoint_check_s = 0.0
        if (move_request["constraints"]["avoid_collision"]
                and not path_request.get('endpoint_collision_prechecked', False)):
            endpoint_started = time.perf_counter()
            goal_check = self.collision_checker.check(
                source[-1],
                safety_distance=float(move_request["constraints"].get("safety_distance", 0.0)),
                allowed_geom_ids=getattr(self.collision_checker, "allowed_target_geom_ids", None),
            )
            if goal_check.in_collision:
                # A colliding endpoint cannot be repaired by routing around an
                # obstacle. Let candidate selection try another configuration;
                # only an interior path collision should trigger cuRobo fallback.
                raise PlanningError(
                    "Goal state is in collision.", code="COLLISION_DETECTED", recoverable=True,
                    details={"location": "goal", "contacts": list(goal_check.contacts)},
                )
            endpoint_check_s = time.perf_counter() - endpoint_started
        # Geometric knots are independent of the later 500 Hz control samples.
        # Linear motion can use coarser knots while keeping collision checks.
        densify_started = time.perf_counter()
        joint_step = 0.04
        if path_request["path_type"] == "linear":
            from execution.config import linear_sampling_settings
            _, joint_step = linear_sampling_settings(move_request)
        waypoints = _densify(source, max_step=joint_step)
        densify_s = time.perf_counter() - densify_started
        path_check_s = 0.0
        if move_request["constraints"]["avoid_collision"]:
            path_check_started = time.perf_counter()
            safety_distance = float(move_request["constraints"].get("safety_distance", 0.0))
            validator = getattr(self.collision_checker, 'validate_execution_path', None)
            kwargs = dict(safety_distance=safety_distance,
                          resolution=collision_resolution,
                          allowed_geom_ids=getattr(self.collision_checker, "allowed_target_geom_ids", None))
            result = (validator(waypoints, **kwargs) if callable(validator) else
                      self.collision_checker.check_path(waypoints, **kwargs))
            if result.in_collision:
                raise CollisionPlanningError("Direct path collides with the robot or environment.", details=result.contacts)
            path_check_s = time.perf_counter() - path_check_started
        velocity_scale = float(move_request["constraints"]["velocity_scale"])
        duration = float(np.sum(np.max(np.abs(np.diff(waypoints, axis=0)), axis=1)) / max(velocity_scale, 0.01))
        trajectory = {
            "planner": self.planner_id,
            "path_type": path_request["path_type"],
            "waypoints": waypoints.tolist(),
            **({"cartesian_joint_waypoints": source.tolist()} if path_request["path_type"] in {"linear", "circular"} else {}),
            "duration": duration,
            "planning_time": time.perf_counter() - started,
            "diagnostics": {
                **path_request.get("diagnostics", {}),
                "planning_stages_s": {
                    "endpoint_collision_check": endpoint_check_s,
                    "endpoint_collision_prechecked": bool(path_request.get('endpoint_collision_prechecked', False)),
                    "path_densification": densify_s,
                    "joint_step_rad": joint_step,
                    "source_waypoint_count": len(source),
                    "densified_waypoint_count": len(waypoints),
                    "direct_path_collision_check": path_check_s,
                    "collision_resolution_rad": collision_resolution,
                },
            },
        }
        proxy = getattr(self.collision_checker, 'planning_proxy', None)
        if proxy is not None and hasattr(proxy, 'snapshot'):
            trajectory['diagnostics']['planning_proxy'] = proxy.snapshot['planning_proxy']
        return trajectory


def _densify(points: np.ndarray, max_step: float) -> np.ndarray:
    output = [points[0]]
    for start, goal in zip(points[:-1], points[1:]):
        count = max(1, int(np.ceil(np.max(np.abs(goal - start)) / max_step)))
        output.extend(start + alpha * (goal - start) for alpha in np.linspace(0.0, 1.0, count + 1)[1:])
    return np.asarray(output)
