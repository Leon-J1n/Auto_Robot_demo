"""Render skill composition from the same expansions used by the simulator."""
from functools import partial
import json
import keyword
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from skills.task_skill import Close, Open, PickAndPlace, PickUp, PlaceOn, Pour, expand_dual_tasks

COMPOSITES = {cls.__name__: cls for cls in (Open, Close, PickUp, PlaceOn, PickAndPlace, Pour)}
PRIMITIVES = ("move_to", "approach", "pick", "put", "retreat", "lift_up", "put_down", "shift_down",
              "push", "pull", "pour", "grasp", "release")


def _node(level, name, cid, /, *, children=None, arm=None, depends_on=None, **params):
    result = dict(level=level, skill_name=name, command_id=cid, parameters=params)
    if arm is not None:
        result["arm"] = arm
    if depends_on is not None:
        result["depends_on"] = depends_on
    if children is not None:
        result["children"] = children
    return result


task_skill = SimpleNamespace(**{k: partial(_node, "task_skill", k) for k in [*COMPOSITES, "move_to"]})
atomic_skill = SimpleNamespace(**{k: partial(_node, "atomic_skill", k) for k in PRIMITIVES})


def _expand(command, scene):
    name = command["skill_name"]
    if name == "PickAndPlace":
        return [make_node(dict(command, skill_name=child, command_id=command["command_id"] + suffix,
                             parameters=command["parameters"][child]), scene)
                for child, suffix in (("PickUp", ""), ("PlaceOn", ".place"))]
    if name == "Pour" or (name == "move_to" and command.get("arm") == "both"
                          and command["parameters"].get("target") == "home"):
        steps = expand_dual_tasks([command], scene)
    elif name in COMPOSITES:
        steps = COMPOSITES[name](command).steps
    else:
        if name not in PRIMITIVES:
            raise ValueError(f"Unknown skill: {name}")
        return None
    return [make_node(step, scene) for step in steps]


def make_node(command, scene):
    name = command["skill_name"]
    children = _expand(command, scene)
    params = dict(command["parameters"])
    if name == "Pour":
        params.update(pouring_arm=command["pouring_arm"], receiving_arm=command["receiving_arm"])
    return _node("task_skill" if children else "atomic_skill", name, command["command_id"],
                 arm=command.get("arm"), depends_on=command.get("depends_on"), children=children, **params)


def index_nodes(nodes, events):
    """Keep tree identity distinct from command IDs reused by nested tasks."""
    previous = {}
    edges = []
    operations = {}
    for index, event in enumerate(events):
        operations.setdefault((event["command_id"], event["arm"]), []).append(index)

    def visit(node, path):
        node["node_id"] = path
        if "children" in node:
            siblings = {child["command_id"]: f"{path}.{i}"
                        for i, child in enumerate(node["children"], 1)}
            for i, child in enumerate(node["children"], 1):
                visit(child, f"{path}.{i}")
                edges.append(dict(kind="contains", source=path, target=child["node_id"]))
                for dep in child.get("depends_on", []):
                    if dep in siblings:
                        edges.append(dict(kind="depends_on", source=siblings[dep], target=child["node_id"]))
        else:
            arm = node.get("arm", "arm1")
            node["action_indices"] = operations.get((node["command_id"], 2 if arm == "arm2" else 1), [])
            if arm in previous:
                edges.append(dict(kind="next_on_arm", source=previous[arm], target=path))
            previous[arm] = path

    roots = {node["command_id"]: str(i) for i, node in enumerate(nodes, 1)}
    for node in nodes:
        visit(node, roots[node["command_id"]])
        for dep in node.get("depends_on", []):
            if dep in roots:
                edges.append(dict(kind="depends_on", source=roots[dep], target=node["node_id"]))
    return edges


def render_node(node, indent=8, aliases=None):
    prefix = " " * indent
    name = node["skill_name"]
    values = {k: node[k] for k in ("arm", "depends_on") if k in node}
    if name not in ("PickAndPlace", "PickUp") and not (
            name == "PlaceOn" and not node["parameters"].get("return_to_pickup")):
        values.update(node["parameters"])
    args = [repr(node["command_id"])]
    for key, value in values.items():
        if aliases and key in ("target", "source") and type(value) is int and value in aliases:
            args.append(f"{key}={aliases[value]}")
        elif not key.isidentifier() or keyword.iskeyword(key):
            args.append("**" + repr({key: value}))
        else:
            args.append(f"{key}={value!r}")
    start = f"{prefix}{node['level']}.{name}(" + ", ".join(args)
    if "children" not in node:
        return start + "),"
    children = "\n".join(render_node(child, indent + 4, aliases) for child in node["children"])
    return f"{start}, children=[\n{children}\n{prefix}]),"


def _parameters(node):
    children = node.get("children", [])
    if node["skill_name"] == "PickAndPlace":
        return {child["skill_name"]: _parameters(child) for child in children}
    if node["skill_name"] == "PickUp":
        return {**children[1]["parameters"], **children[2]["parameters"]}
    if node["skill_name"] == "PlaceOn" and not node["parameters"].get("return_to_pickup"):
        return children[1]["parameters"]
    return dict(node["parameters"])


def compile_commands(nodes, scene, originals):
    commands = []
    for node in nodes:
        params = _parameters(node)
        cmd = {k: node[k] for k in ("command_id", "skill_name", "arm", "depends_on") if k in node}
        if node["skill_name"] == "Pour":
            for role in ("pouring_arm", "receiving_arm"):
                cmd[role] = params.pop(role)
        cmd["parameters"] = params
        original = originals.get(cmd["command_id"], {})
        for key, value in original.items():
            if key not in ("arm", "depends_on", "receiving_arm", "pouring_arm"):
                cmd.setdefault(key, value)
        # The runner plans related phases together. Never silently ignore an edited leaf.
        if render_node(make_node(cmd, scene)) != render_node(node):
            raise ValueError(f"Skill expansion mismatch: {cmd['command_id']}")
        commands.append(cmd)
    return commands


def run_skills(script, nodes, *, viewer=False):
    import numpy as np
    from demo.run_demo import DEFAULT_SIMPLATFORM_LIBRARY, ROOT, run
    folder = Path(script).resolve().parent
    tree = json.loads((folder / "skill_tree.json").read_text(encoding="utf8"))
    task = tree["request"]
    with np.load(folder / "paths.npz", allow_pickle=False) as archive:
        scene = json.loads(str(archive["meta"]))["scene"]
    originals = {c["command_id"]: c for c in task["commands"]}
    task["commands"] = compile_commands(nodes, scene, originals)
    task["scene_file"] = "scene.json"
    target = ROOT / ".cache/generated_runs" / uuid4().hex
    target.mkdir(parents=True)
    (target / "scene.json").write_text(json.dumps(scene, ensure_ascii=False), encoding="utf8")
    print("Simulation output:", target / "output", flush=True)
    (target / "task.json").write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf8")
    os.environ.setdefault("SIM_PLATFORM_LIBRARY", str(DEFAULT_SIMPLATFORM_LIBRARY))
    options = tree["options"]
    # Earlier local bundles included this optional flag even for standard runs.
    if options.get("pts_estimate") is False:
        options.pop("pts_estimate")
    report = run(target / "task.json", output_dir=target / "output", viewer=viewer, **options)
    if not report["success"]:
        raise RuntimeError(report.get("error") or report.get("status"))
    return report
