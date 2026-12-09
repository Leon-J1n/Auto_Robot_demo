"""Conservative oriented boxes for world obstacles, fitted in each body's local frame."""

import numpy as np
from scipy.spatial import ConvexHull, QhullError


MAX_BOXES_PER_GROUP = 25
MIN_SPLIT_GAIN = 0.02  # Fraction of the parent box's volume saved by a split.
FIT_VERSION = 'grouped_obb_v1'


def _best_split(indices, lows, highs):
    """Find a spatial partition that removes empty volume. Never cut a convex part."""
    if len(indices) < 2:
        return 0., None
    lower, upper = lows[indices], highs[indices]
    parent_volume = np.prod(upper.max(axis=0) - lower.min(axis=0))
    best_gain = parent_volume * MIN_SPLIT_GAIN
    children = None
    for keys in (lower, upper, (lower + upper) / 2):
        for axis in range(3):
            order = np.argsort(keys[:, axis], kind='stable')
            lo, hi = lower[order], upper[order]
            left_size = np.maximum.accumulate(hi)[:-1] - np.minimum.accumulate(lo)[:-1]
            right_size = (np.maximum.accumulate(hi[::-1])[:-1]
                          - np.minimum.accumulate(lo[::-1])[:-1])[::-1]
            gains = parent_volume - left_size.prod(axis=1) - right_size.prod(axis=1)
            cut = int(gains.argmax())
            if gains[cut] > best_gain:
                best_gain = gains[cut]
                children = indices[order[:cut + 1]], indices[order[cut + 1:]]
    return (best_gain, children) if children is not None else (0., None)


def _initial_groups(lows, highs, open_container):
    indices = np.arange(len(lows))
    if len(indices) == 1:
        return [indices]
    low, high = lows.min(axis=0), highs.max(axis=0)
    span = np.maximum(high - low, 1.e-12)
    widths = (highs - lows) / span
    # An open shell can be poorly served by any single binary split: both sides
    # of that split can still span the floor. Seed its floor and four side walls.
    scores = np.column_stack(((lows - low) / span + widths, (high - highs) / span + widths))
    sides = np.argmin(scores[:, :5], axis=1)
    groups = [indices[sides == side] for side in np.unique(sides)]
    cost = sum(np.prod(highs[g].max(axis=0) - lows[g].min(axis=0)) for g in groups)
    if open_container or cost < (1 - MIN_SPLIT_GAIN) * np.prod(high - low):
        return groups
    return [indices]


def _fit_box(points):
    """Choose a compact orientation, then bound every source vertex in that frame."""
    axes = np.eye(3)
    best_volume = np.prod(np.ptp(points, axis=0))
    try:
        hull = ConvexHull(points)
    except QhullError:
        # Preserve the plane or line of degenerate input instead of enclosing a
        # tilted flat part in a full body-axis box.
        centered = points - points.mean(axis=0)
        _, principal = np.linalg.eigh(centered.T @ centered)
        if np.linalg.det(principal) < 0:
            principal[:, 0] *= -1
        if np.prod(np.ptp(points @ principal, axis=0)) < best_volume:
            axes = principal
        hull = None
    if hull is not None:
        boundary = points[hull.vertices]
        # Bound orientation-search cost for detailed assets. Sampling candidate
        # frames never samples away any vertices from the enclosure.
        faces = np.linspace(0, len(hull.simplices) - 1, min(640, len(hull.simplices)), dtype=int)
        triangle = points[hull.simplices[faces]]
        normal = hull.equations[faces, :3]
        for a, b in ((1, 0), (2, 0), (2, 1)):
            edges = triangle[:, a] - triangle[:, b]
            lengths = np.linalg.norm(edges, axis=1)
            valid = lengths > 1.e-12
            z = normal[valid]
            y = np.cross(z, edges[valid] / lengths[valid, None])
            y /= np.linalg.norm(y, axis=1)[:, None]
            frames = np.stack((np.cross(y, z), y, z), axis=-1)
            # Limit the temporary projection array, including for large convex hulls.
            batch = max(1, min(32, 131072 // len(boundary)))
            for start in range(0, len(frames), batch):
                candidates = frames[start:start + batch]
                volumes = np.ptp(boundary @ candidates, axis=1).prod(axis=1)
                best = int(volumes.argmin())
                if volumes[best] < best_volume * (1 - 1.e-10):
                    axes, best_volume = candidates[best], volumes[best]
    projected = points @ axes
    low, high = projected.min(axis=0), projected.max(axis=0)
    transform = np.eye(4)
    transform[:3, :3] = axes
    transform[:3, 3] = axes @ ((low + high) / 2)
    return transform, (high - low) / 2 + 1.e-8


def fit_environment_boxes(parts, *, open_container=False):
    """Fit a bounded number of boxes to one rigid body and one collision-policy row."""
    lows = np.array([part.min(axis=0) for part in parts])
    highs = np.array([part.max(axis=0) for part in parts])
    groups = _initial_groups(lows, highs, open_container)

    def best_split(group, try_principal):
        gain, children = _best_split(group, lows, highs)
        if children is not None or not try_principal or len(group) < 2:
            return gain, children
        # A pair of tilted parallel walls can overlap in all three body-axis
        # projections. Check their principal axes before accepting one box.
        points = np.concatenate([parts[i] for i in group])
        _, axes = np.linalg.eigh(np.cov(points, rowvar=False))
        projected = [parts[i] @ axes for i in group]
        lower = np.array([p.min(axis=0) for p in projected])
        upper = np.array([p.max(axis=0) for p in projected])
        gain, children = _best_split(np.arange(len(group)), lower, upper)
        return (gain, tuple(group[c] for c in children)) if children is not None else (0., None)

    # Compare spatial gains in a common frame before spending any remaining
    # budget on gaps that are only visible in a group's principal axes.
    for try_principal in (False, True):
        if len(groups) >= MAX_BOXES_PER_GROUP:
            break
        splits = [best_split(g, try_principal) for g in groups]
        while len(groups) < MAX_BOXES_PER_GROUP:
            index = max(range(len(groups)), key=lambda i: splits[i][0])
            _, children = splits[index]
            if children is None:
                break
            del groups[index], splits[index]
            groups.extend(children)
            if len(groups) < MAX_BOXES_PER_GROUP:
                splits.extend(best_split(child, try_principal) for child in children)
    return [(group, *_fit_box(np.concatenate([parts[i] for i in group]))) for group in groups]
