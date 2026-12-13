"""Publish one complete code bundle after successful top-level MuJoCo execution."""
import json
from pathlib import Path
import shutil
from tempfile import mkdtemp


_HEADER = '''from pathlib import Path
import sys

# Run from the repository root or an output directory inside the checkout.
for root in (Path.cwd(), *Path(__file__).resolve().parents):
    if (root / "demo/codegen/__init__.py").is_file():
        sys.path.insert(0, str(root))
        break

'''


def atomic_source(events, timestep):
    from .replay import operation
    lines = ['"""MuJoCo 仿真专用。关节用弧度，基座系 TCP 用米和固定 XYZ 欧拉角（度）。"""',
             _HEADER, "from demo.codegen.replay import run_actions", "", "", "def main(sim):"]
    for event in events:
        name, args = operation(event)
        args = ", ".join(f"{key}={value!r}" for key, value in args.items())
        lines.append(f"    # t={event['step'] * timestep:.4f} s")
        lines.append(f"    sim.{name}({args})")
    if not events:
        lines.append("    pass  # 本次执行没有运动或夹爪动作")
    lines += ["", "", 'if __name__ == "__main__":',
              '    run_actions(__file__, main, viewer="--viewer" in sys.argv)', ""]
    return "\n".join(lines)


def skill_source(nodes, objects=None):
    import re
    from .skills import render_node

    aliases = {}
    def collect(node):
        for key in ("target", "source"):
            oid = node["parameters"].get(key)
            if type(oid) is int and str(oid) in (objects or {}):
                label = re.sub("[^a-z0-9_]", "_", objects[str(oid)].lower())
                aliases[oid] = f"obj_{label}_{oid}"
        for child in node.get("children", []):
            collect(child)

    for node in nodes:
        collect(node)
    lines = ['"""按任务顺序展开技能树。双臂依赖由仿真调度器处理。"""',
             _HEADER, "from demo.codegen.skills import atomic_skill, task_skill, run_skills",
             "", "", "def main():"]
    lines.extend(f"    {alias} = {oid}" for oid, alias in aliases.items())
    lines.append("    return [")
    lines.extend(render_node(node, aliases=aliases) for node in nodes)
    lines += ["    ]", "", "", 'if __name__ == "__main__":',
              '    run_skills(__file__, main(), viewer="--viewer" in sys.argv)', ""]
    return "\n".join(lines)


def export_run(output, report, task, scene_file, trace, model, data, xml, *,
               cameras, dual=False, catalog=None, gpu=False, collision_model=None, pts_estimate=False, **_):
    if not report.get("success"):
        return
    temp = None
    try:
        from .skills import make_node, index_nodes
        output = Path(output).resolve()
        temp = Path(mkdtemp(prefix=".codegen-", dir=output))
        dest = output / "generated_code"
        if isinstance(scene_file, dict):
            scene = scene_file
        else:
            scene = json.loads(Path(scene_file).read_text(encoding="utf8"))
        nodes = [make_node(cmd, scene) for cmd in task["commands"]]
        metadata = dict(model=str(Path(xml).resolve().relative_to(output)), cameras=cameras,
                        dual=dual, scene=scene)
        trace.save(temp / "paths.npz", model, data, metadata)
        objects = {str(o["object_id_in_scene"]): o["object_name_in_scene"] for o in scene["objects"]}
        edges = index_nodes(nodes, trace.events)
        for filename, source in (("atomic_actions.py", atomic_source(trace.events, model.opt.timestep)),
                                 ("skill_chain.py", skill_source(nodes, objects))):
            compile(source, filename, "exec")
            (temp / filename).write_text(source, encoding="utf8")
        tree = dict(version=1, request=task, nodes=nodes, schedule=report.get("schedule", []),
                    objects=objects, edges=edges,
                    options=dict(catalog=str(Path(catalog).resolve()) if catalog else None,
                                 gpu=gpu, collision_model=collision_model, pts_estimate=pts_estimate,
                                 start_object_library=True),
                    actions=trace.events, timestep_s=model.opt.timestep)
        (temp / "skill_tree.json").write_text(json.dumps(tree, ensure_ascii=False, indent=2,
                                                        allow_nan=False), encoding="utf8")
        temp.rename(dest)
        report["generated_code"] = dict(directory="generated_code", actions=len(trace.events),
                                        physics_steps=trace.count)
    except Exception as exc:
        # An export error must not trigger a second execution of a successful robot task.
        report["code_export_error"] = str(exc)
        print(f"warning|generated_code|{exc}", flush=True)
    finally:
        if temp is not None and temp.exists():
            shutil.rmtree(temp, ignore_errors=True)
