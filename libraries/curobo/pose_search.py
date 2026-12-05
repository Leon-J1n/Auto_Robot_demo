"""Choose a validated joint trajectory for a single Cartesian target."""
from time import perf_counter


def select_pose_path(stages, *, direct, detour, path_score, quality_met, deadline):
    """Try each ranked IK endpoint directly, then around obstacles before moving on."""
    best = None
    checked = set()
    direct_checks = graph_checks = solution_count = 0
    accepted = False
    for ranked, early in stages:
        solution_count = len(ranked)
        for endpoint_score, endpoints in ranked:
            if perf_counter() >= deadline:
                break
            if early and not quality_met(endpoint_score, endpoints):
                continue
            # Refined batches retain the original LM seeds alongside new IK.
            key = tuple(endpoints[1])
            if key in checked:
                continue
            checked.add(key)
            if best is not None and endpoint_score[1] > best[0][0]:
                continue  # Endpoint travel lower-bounds the cost of any detour.
            direct_checks += 1
            path = direct(endpoints)
            score = endpoint_score
            if path is None and detour is not None and perf_counter() < deadline:
                graph_checks += 1
                path = detour(endpoints)
                if path is not None:
                    score = path_score(path['positions'])
            if path is None:
                continue
            if best is None or score < best[0]:
                best = (score, path)
            accepted = quality_met(best[0], best[1]['positions'])
            if accepted:
                break
        if accepted:
            break
        if perf_counter() >= deadline:
            if best is None:
                raise TimeoutError('cuRobo pose candidate planning exceeded its budget')
            break
    return best, {'ik_solutions': solution_count, 'ik_paths_checked': direct_checks,
                  'ik_graph_attempts': graph_checks}
