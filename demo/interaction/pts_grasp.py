"""Adapt full TCP candidates to the command runner without VLM estimation."""
from copy import deepcopy

from skills.atomic_action.perception import get_frame, get_state
from skills.atomic_action.perception.pts_estimate import PointCloudPoseEstimator
from .object_library import (
    GraspResolutionError, ObjectLibraryGraspResolver, control_from_grasp_frame,
    model_id_for, scene_object_by_id,
)
from .visual_targets import infer_operation_ids


class PointCloudGraspResolver(ObjectLibraryGraspResolver):
    """Share an estimate within one interaction, never across pick/place cycles."""

    def __init__(self, client, blackboard, backend, *, commands, predictor, arm="arm1"):
        super().__init__(client, blackboard)
        self.backend = backend
        self.arm = arm
        self.estimator = PointCloudPoseEstimator(predictor)
        self.commands = {str(c["command_id"]): c for c in commands}
        self.operation_ids = infer_operation_ids(commands)
        self.estimates = []
        self._cache = {}
        self.operation = None
        self.source_ids = {}
        source = None
        for cmd in commands:
            if cmd["skill_name"] == "pick":
                source = cmd["parameters"]["target"]
            elif cmd["skill_name"] in ("put", "release"):
                if source is not None and cmd["skill_name"] == "put":
                    self.source_ids[str(cmd["command_id"])] = source
                source = None

    def set_command_context(self, command_id):
        key = str(command_id)
        self.operation = self.operation_ids.get(key, key)

    def is_visual_place(self, target_id):
        return self.commands.get(self.operation, {}).get("skill_name") == "put"

    def resolve(self, target_id, resources, state, *, preflight=False):
        self.blackboard.observe(state)
        obj = scene_object_by_id(resources.scene, target_id)
        name = obj["object_name_in_scene"]
        key = (self.operation, name)
        if key in self._cache:
            return deepcopy(self._cache[key])

        command = self.commands.get(self.operation, {})
        params = command.get("parameters", {})
        kind = "place" if self.is_visual_place(target_id) else "grasp"
        camera = params.get("camera_id", "global")
        instruction = [params.get("target_description") or name]
        if params.get("link"):
            instruction.append(f"link={params['link']}")
        if params.get("grasp_type"):
            instruction.append(f"grasp_type={params['grasp_type']}")
        if kind == "place":
            if self.operation in self.source_ids:
                source = scene_object_by_id(resources.scene, self.source_ids[self.operation])
                instruction.append(f"source={source['object_name_in_scene']}")
            for field in ("relation", "distance_m", "held_object_height_mm"):
                if field in params:
                    instruction.append(f"{field}={params[field]}")

        record = dict(source="pts_estimate", operation_id=self.operation, arm=self.arm,
                      point_type=kind, target_id=target_id, target_name=name, camera_id=camera,
                      preflight=preflight, instruction=", ".join(instruction))
        self.estimates.append(record)
        try:
            frame = get_frame(self.backend, camera)
            measured = get_state({self.arm: self.backend}, self.arm)
            record.update(camera_id=frame.camera_id, sequence=frame.sequence, timestamp=frame.timestamp)
            estimate = self.estimator.estimate_frame(
                frame, state=measured, point_type=kind, target=obj["object_id_in_scene"],
                instruction=record["instruction"],
            )
            record["candidate_count"] = len(estimate.candidates)
            if not estimate.candidates:
                raise GraspResolutionError("点云预测器未返回候选位姿")
        except Exception as exc:
            record["error"] = str(exc)
            error = GraspResolutionError(f"pts_estimate {self.operation} ({name}): {exc}")
            error.details = dict(error_code="PTS_ESTIMATE_FAILED", failed_stage="target_resolution",
                                 target_name=name, error_message=str(error))
            raise error from exc

        calibration = control_from_grasp_frame(resources)
        candidates = []
        for index, pose in enumerate(estimate.candidates):
            tcp = pose.world_from_tcp
            candidates.append(dict(
                grasp_index=index, pose_source="pts_estimate", confidence=pose.confidence,
                gripper_width_m=pose.gripper_width_m, world_from_control=tcp.tolist(),
                world_from_grasp=(tcp @ calibration).tolist(),
            ))
        resolved = dict(target_id=obj["object_id_in_scene"], target_name=name,
                        model_id=model_id_for(obj), model_name=name, source_url=None,
                        control_from_grasp=calibration.tolist(), candidates=candidates,
                        blackboard_revision=self.blackboard.revision, visual_estimate=record)
        if params.get("link"):
            resolved["link"] = params["link"]
        self._cache[key] = deepcopy(resolved)
        return resolved

    def remember_selection(self, resolved):
        super().remember_selection(resolved)
        # The subsequent pick/put must use the endpoint chosen for its approach.
        key = (resolved["visual_estimate"]["operation_id"], resolved["target_name"])
        if "grasp_index" not in self.commands.get(key[0], {}).get("parameters", {}):
            self._cache[key]["candidates"] = [deepcopy(resolved["selected"])]

    @staticmethod
    def select_gpu_place(resolved, search):
        # The GPU height search assumes one rotation per batch. Each prediction
        # already specifies a complete pose, so never synthesize height variants.
        for pose in resolved["candidates"]:
            point = dict(resolved, candidates=[dict(pose, placement_height_offset_m=0.)])
            choice, _ = search(point)
            if choice is not None:
                return choice
        raise GraspResolutionError("点云放置候选均未通过路径检查")
