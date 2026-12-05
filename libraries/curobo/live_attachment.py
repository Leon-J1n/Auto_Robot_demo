"""Update passive joints and a rigid grasp in a resident runtime planner."""
from itertools import combinations

import numpy as np

from .conversion.runtime import PAYLOAD_LINK


class LiveAttachment:
    def __init__(self, kinematics):
        import torch

        params = kinematics.config.kinematics_config
        self.slots = params.get_sphere_index_from_link_name(PAYLOAD_LINK).cpu().numpy()
        self.link_indices = params.link_sphere_idx_map.cpu().numpy()
        pairs = kinematics.get_self_collision_config().collision_pairs
        original = pairs.cpu().numpy()
        # Native pairs exclude same-link pairs. Keep only the rows touching
        # the payload, so the robot's existing self policy stays intact.
        payload = np.isin(original, self.slots)
        rows = np.flatnonzero(payload.any(axis=1))
        if len(rows) != len(self.slots) * (len(self.link_indices) - len(self.slots)):
            raise ValueError('Native collision table is missing reserved payload/robot pairs')
        self.rows = pairs.new_tensor(rows, dtype=torch.long)
        self.original = original[rows].copy()
        payload_column = payload[rows, 1].astype(int)
        indices = np.arange(len(rows))
        self.other = self.original[indices, 1 - payload_column]
        self.slot = np.searchsorted(self.slots, self.original[indices, payload_column])

    def update(self, kinematics, converted, policy):
        import torch

        params = kinematics.config.kinematics_config
        live = converted['live_attachment']
        matrices = live['fixed_transforms']
        names = [name for name in matrices if name in params.link_name_to_idx_map]
        if names:
            indices = [params.link_name_to_idx_map[name] for name in names]
            params.fixed_transforms[indices] = params.fixed_transforms.new_tensor([matrices[n][:3] for n in names])
        balls = np.zeros((len(self.slots), 4), np.float32)
        balls[:, 3] = -100.
        ids = np.asarray(live['geom_ids'], dtype=int)
        if ids.size:
            balls[:len(ids)] = live['spheres']
        params.update_link_spheres(PAYLOAD_LINK, params.link_spheres.new_tensor(balls))
        lookup = {index: converted['geometry_links'][name] for name, index in
                  params.link_name_to_idx_map.items() if name in converted['geometry_links']}
        geom_ids = np.array([lookup[i] for i in self.link_indices])
        geom_ids[self.slots[:len(ids)]] = ids
        # World thresholds still address each original geometry, including
        # distinct support-contact exceptions on different parts of a payload.
        converted['sphere_geometry_ids'] = geom_ids.tolist()
        active = np.zeros((len(self.slots), max(0, int(geom_ids.max())) + 1), dtype=bool)
        if ids.size:
            groups = {gid: np.flatnonzero(ids == gid) for gid in set(ids)}
            robot_ids = set(converted['geometry_links'].values()) - {-1}
            for group in groups:
                valid = []
                for other in robot_ids:
                    pair = tuple(sorted((group, other)))
                    if pair in policy['allowed']:
                        continue
                    if pair in policy['overrides']:
                        raise ValueError(f'Unsupported payload/robot self distance override: {pair}')
                    valid.append(other)
                active[np.ix_(groups[group], valid)] = True
            # Distances inside one rigid payload are invariant across the path.
            for first, second in combinations(groups, 2):
                pair = tuple(sorted((first, second)))
                if pair in policy['allowed']:
                    continue
                a, b = balls[groups[first]], balls[groups[second]]
                gap = np.linalg.norm(a[:, None, :3] - b[:, :3], axis=2) - a[:, None, 3] - b[:, 3]
                if gap.min() < policy['overrides'].get(pair, policy['margin']):
                    raise ValueError(f'Rigid payload has an internal collision: {pair}')
        selected = active[self.slot, geom_ids[self.other]]
        masked = self.original.copy()
        masked[~selected] = self.slots[-1]
        pairs = kinematics.get_self_collision_config().collision_pairs
        pairs.index_copy_(0, self.rows, torch.as_tensor(masked, device=pairs.device))
