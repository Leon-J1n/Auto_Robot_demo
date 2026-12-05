"""Demo put: approach from world +Z, descend, release, and retreat."""
from copy import deepcopy
from time import perf_counter

import numpy as np

from atomic_action.motion.common.interaction import pose_request
from demo.interaction.object_library import GraspResolutionError
from libraries.curobo.linear import offset_world_target

from atomic_skill.pick import DemoInteractionPick
from demo.interaction.command_converter import _deep_merge


def validate_release_request(request):
    """Normalize the small release request used by the demo put skill."""
    if not isinstance(request, dict) or not isinstance(request.get('target'), dict):
        raise ValueError('release request requires an object target')
    request.setdefault('release', {})
    if not isinstance(request['release'], dict):
        raise ValueError('release must be an object')
    request['release'].setdefault('operation', 'release')
    if request['release']['operation'] not in {'release', 'verify_only'}:
        raise ValueError('release.operation must be release or verify_only')
    request.setdefault('strategy_params', {})
    return request


class PutTargetError(ValueError):
    def __init__(self, held_name):
        super().__init__(f'Cannot place {held_name} onto itself')
        self.details = {
            'error_code': 'PUT_TARGET_IS_HELD_OBJECT',
            'failed_stage': 'target_resolution',
            'error_message': str(self),
            'held_object': held_name,
            'destination': held_name,
        }


def validate_put_destination(release_request, destination_name):
    if release_request['target']['object_id'] == destination_name:
        raise PutTargetError(destination_name)


def put_release_request(parameters, controller):
    """Build a release request without requiring a prevalidated grasp."""
    held_name = getattr(controller, 'held_name', None)
    request = _deep_merge({'target': {'type': 'object',
                                      'object_id': held_name or '__current_grasp__'}},
                          parameters.get('release_request', {}))
    request = validate_release_request(request)
    if request['release']['operation'] != 'release':
        raise ValueError('put requires release.operation=release')
    return request


class DemoInteractionPut(DemoInteractionPick):
    def prepare(self, request, state, *, plan_candidate=None):
        if plan_candidate is not None:
            return self._prepare_gpu_place(request, state, plan_candidate)
        base, resolved, goal, _, requested_path = self._resolve_request(
            request, state, prefer_direct=False, allow_fixed_orientation=True)
        # The shared search subtracts direction * distance from the goal.
        return self._prepare_approach(base, resolved, goal, requested_path, state,
                                      np.array([0., 0., -1.]), skill='put')




    def _prepare_gpu_place(self, request, state, plan):
        selected_part = None

        def search(base, point, grasp_index):
            nonlocal selected_part
            candidates = sorted((c for c in point['candidates']
                                 if grasp_index is None or c['grasp_index'] == grasp_index),
                                key=lambda c: c['placement_height_offset_m'])
            if not candidates:
                raise GraspResolutionError(f'No placement candidate for grasp index {grasp_index}')
            poses = [np.asarray(candidate['world_from_control']) for candidate in candidates]
            targets = [pose_request(pose) for pose in poses]
            move = {**base, 'target': targets[0]}
            parts, choice = self._prepare_approach(move, dict(point), poses[0],
                base['motion']['path_type'], state, np.array([0., 0., -1.]), skill='put')
            linear = parts[0]['request']
            joint = parts[0]['direct_pick_fallback']
            heights = [c['placement_height_offset_m'] for c in candidates]
            attempts = []

            # Heights at a given visual point share the same tool orientation.
            # The worker screens their IK in batches and checks the full path in
            # height order. If no descent works, try collision-free joint paths.
            if len(poses) > 1:
                linear['strategy_params']['linear_target_offsets_world'] = [
                    (pose[:3, 3] - poses[0][:3, 3]).tolist() for pose in poses[1:]]
                joint.setdefault('strategy_params', {})['pose_target_candidates_world'] = targets[1:]
            motions = [(linear, 'linear_target_batch')]
            if not base['constraints'].get('keep_end_effector_orientation'):
                motions.append((joint, 'pose_target_batch'))
            for motion, batch_key in motions:
                started = perf_counter()
                result = plan(motion)
                attempt = {'candidate_heights_m': heights, 'path_type': motion['motion']['path_type'],
                           'elapsed_s': perf_counter() - started, 'success': result['success']}
                attempts.append(attempt)
                if result['success']:
                    trajectory = result['trajectory']
                    batch = trajectory['diagnostics'].get(batch_key, {})
                    index = batch['selected_index'] if len(poses) > 1 else 0
                    candidate = candidates[index]
                    attempt.update(placement_height_offset_m=heights[index], batch=deepcopy(batch))
                    # Execute only the chosen pose even if the world changes
                    # between selection and execution and a fresh plan is needed.
                    selected_move = deepcopy(motion)
                    strategy = selected_move['strategy_params']
                    offsets = strategy.pop('linear_target_offsets_world', [])
                    strategy.pop('pose_target_candidates_world', None)
                    selected_move['target'] = targets[index]
                    if offsets and index:
                        selected_move['target'] = offset_world_target(targets[0], offsets[index - 1])
                    selected_part = {'phase': 'contact', 'request': selected_move}
                    choice.update(selected=candidate, joint_positions=trajectory['waypoints'][-1],
                                  ik_solver='curobo', placement_height_attempts=attempts)
                    choice['approach']['path_type'] = motion['motion']['path_type']
                    return choice, attempts
                error = result['error']
                attempt['error'] = deepcopy(error)
                if error.get('failed_stage') != 'planning' or error.get('recoverable') is False:
                    exc = GraspResolutionError(error['error_message'])
                    exc.details = error
                    raise exc
            return None, attempts

        _, resolved, _, _, _ = self._resolve_request(request, state, prefer_direct=False,
            allow_fixed_orientation=True, place_search=search)
        return [selected_part], resolved
