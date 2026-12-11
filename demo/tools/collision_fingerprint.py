"""Read-only collision provenance report; never generates or selects a cache.

Run with the same Python environment and existing output as the failed task.
Historical outputs do not contain a complete planning-policy snapshot: this
report explicitly distinguishes current source files from recorded artifacts.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.metadata
import json
from pathlib import Path
import platform
import subprocess
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def component(obj, kind):
    return next((c["properties"] for c in obj.get("components", [])
                 if c["component_type"] == kind), {})


def constants(path, names):
    """Read generation defaults without importing native collision libraries."""
    result = {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id in names:
                value = node.value
                if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "dict":
                    result[target.id] = {kw.arg: ast.literal_eval(kw.value) for kw in value.keywords}
                else:
                    result[target.id] = ast.literal_eval(value)
    return result


def portable_path(path):
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def file_record(path):
    return {"path": portable_path(path), "sha256": digest(path) if path.is_file() else None}


def mesh_path(filename, urdf):
    # Match the default package search; explicit package mappings require review.
    if filename.startswith("package://"):
        relative = filename[10:]
        return next((p / relative for p in urdf.parents if (p / relative).is_file()),
                    urdf.parent / relative)
    path = Path(filename.removeprefix("file://"))
    return path if path.is_absolute() else urdf.parent / path


def source_assets(scene, asset_root):
    records = []
    for obj in scene["objects"]:
        ref = component(obj, "MetadataRef")
        if ref.get("type") not in {"robot", "model"}:
            continue
        ident = ref.get("object_id", str(ref.get("path", "")).rsplit("/", 1)[-1])
        directory = asset_root / ("robots" if ref["type"] == "robot" else "models") / str(ident)
        manifests = sorted(directory.glob("*_files.json"))
        if len(manifests) != 1:
            records.append({"object_name": obj["object_name_in_scene"], "error": "Missing or ambiguous asset file manifest"})
            continue
        entrance = directory / read_json(manifests[0])["path"]
        record = {"object_name": obj["object_name_in_scene"], "asset_type": ref["type"],
                  "asset_manifest": file_record(manifests[0]), "entrance": file_record(entrance),
                  "scene_transform": component(obj, "Transform"),
                  "collision_geometry": component(obj, "RobotModelRef").get("collision_geometry"),
                  "source_mesh_sha256": [], "robot_urdf_sha256": None}
        if entrance.is_file() and entrance.suffix.lower() == ".urdf":
            record["robot_urdf_sha256"] = digest(entrance) if ref["type"] == "robot" else None
            root = ET.parse(entrance).getroot()
            record["joint_adjacency"] = sorted(sorted([j.find("parent").get("link"), j.find("child").get("link")])
                                                  for j in root.findall("joint"))
            for link in root.findall("link"):
                for kind in ("visual", "collision"):
                    for index, item in enumerate(link.findall(kind)):
                        node = item.find("geometry/mesh")
                        if node is None:
                            continue
                        path = mesh_path(node.get("filename"), entrance)
                        origin = item.find("origin")
                        record["source_mesh_sha256"].append({"link_name": link.get("name"), "kind": kind,
                            "index": index, **file_record(path), "mesh_scale": node.get("scale", "1 1 1"),
                            "origin": dict(origin.attrib) if origin is not None else {}})
        elif entrance.is_file():
            record["source_mesh_sha256"].append(file_record(entrance))
        records.append(record)
    return records


def runtime_geometry(output):
    path = output / "runtime/mujoco/scene.mjcf.xml"
    root = ET.parse(path).getroot()
    meshes = {}
    for mesh in root.findall("asset/mesh"):
        filename = mesh.get("file", "")
        # Output may have been copied from another host: prefer its bundled alias.
        basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
        candidates = [path.parent / "urdf_meshes" / basename, path.parent / filename, Path(filename)]
        asset = next((p for p in candidates if p.is_file()), candidates[0])
        meshes[mesh.get("name")] = {**file_record(asset), "recorded_file": filename,
                                   "mesh_attributes": {k: v for k, v in mesh.attrib.items() if k not in {"name", "file"}}}
    links = []
    for body in root.findall(".//body"):
        geoms = []
        for geom in body.findall("geom"):
            if geom.get("group") != "3":
                continue
            geoms.append({"name": geom.get("name"), "attributes": dict(geom.attrib),
                          "convex_part_sha256": meshes.get(geom.get("mesh"), {}).get("sha256"),
                          "mesh": meshes.get(geom.get("mesh"))})
        if geoms:
            links.append({"link_name": body.get("name"), "body_transform": dict(body.attrib),
                          "convex_part_count": len(geoms), "convex_parts": geoms})
    return {"compiled_scene": file_record(path), "links": links,
            "collision_exemptions": sorted(sorted([n.get("body1"), n.get("body2")])
                                           for n in root.findall("contact/exclude"))}


def cache_inventory(cache_root, runtime, output):
    used_hashes = {p["convex_part_sha256"] for link in runtime["links"] for p in link["convex_parts"]
                   if p["convex_part_sha256"]}
    referenced = set()
    results = output / "commands/results.jsonl"
    if results.exists():
        def walk(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == "urdf" and isinstance(item, str) and "/robots/" in item.replace("\\", "/"):
                        referenced.add(item.replace("\\", "/").split("/robots/")[-1].split("/")[0])
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
        for line in results.read_text(encoding="utf-8").splitlines():
            if line.strip():
                walk(json.loads(line))
    records = []
    for path in sorted(cache_root.glob("**/manifest.json")):
        record = read_json(path)
        is_robot = "links" in record
        parts = record.get("parts", [])
        match = used_hashes & {p.get("sha256") for p in parts}
        if not match and not (is_robot and path.parent.name in referenced):
            continue
        files = []
        entries = record.get("files", {}).items() if is_robot else ((p["file"], p["sha256"]) for p in parts)
        for filename, expected in entries:
            original = Path(filename)
            actual = original if original.is_absolute() else path.parent / original
            files.append({"recorded_file": filename, "expected_sha256": expected,
                          "actual_sha256": digest(actual) if actual.is_file() else None})
        records.append({"cache_key": path.parent.name, "kind": "robot" if is_robot else "mesh",
                        "manifest": file_record(path), "identity": record.get("identity"),
                        "links": record.get("links"), "parts": parts, "files": files,
                        "evidence": "recorded_runtime_urdf_reference" if is_robot else "runtime_part_content_match"})
    return {"recorded_robot_cache_keys": sorted(referenced), "matched_manifests": records,
            "missing_recorded_robot_cache_keys": sorted(referenced - {r["cache_key"] for r in records if r["kind"] == "robot"}),
            "other_cache_directories_are_not_assumed_loaded": True}


def build_report(commands, output, asset_root, cache_root):
    task = read_json(commands)
    scene_file = commands.parent / task["scene_file"]
    scene = read_json(scene_file)
    runtime = runtime_geometry(output)
    versions = {}
    for name in ("coacd", "trimesh", "fast-simplification", "mujoco", "numpy", "scipy"):
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    source_paths = ["collision/assets/mesh.py", "collision/assets/robot_visual.py",
                    "collision/proxy.py", "collision/planning_policy.py", "collision/mounting.py",
                    "collision/backends/simplatform_fcl.py", "execution/backends/mujoco/scene_compiler.py",
                    "planning/planners/collision_free_planner.py", "skills/atomic_action/motion/common/action.py"]
    git = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    return {"schema_version": 1, "git_commit": git.stdout.strip(),
            "environment": {"python": platform.python_version(), "platform": platform.platform()},
            "dependency_versions": versions, "commands": file_record(commands), "scene": file_record(scene_file),
            "source_assets": source_assets(scene, asset_root),
            "decomposition_options": {"mesh": constants(ROOT / "collision/assets/mesh.py", {"SETTINGS"}),
                "robot": constants(ROOT / "collision/assets/robot_visual.py", {"DEFAULTS", "DECOMPOSITION_SETTINGS"})},
            "code_sha256": {p: digest(ROOT / p) for p in source_paths},
            "declared_collision_exemptions": [{"object_name": o["object_name_in_scene"],
                "RobotModelRef": component(o, "RobotModelRef"), "RobotDriver": component(o, "RobotDriver")}
                for o in scene["objects"] if component(o, "RobotModelRef") or component(o, "RobotDriver")],
            "runtime": runtime, "cache": cache_inventory(cache_root, runtime, output),
            "limitations": ["Source assets, dependencies, code and manifests describe the CURRENT host; they are not historical run attestations.",
                "Compiled XML exemptions are recorded physics rules, not a complete snapshot of dynamic planning exemptions or an approval record.",
                "Content matching identifies equal cache artifacts; it does not prove which absolute cache path the process opened.",
                "Scale/origin/compiled transforms are recorded for review; duplicate application is not automatically ruled out.",
                "Raw URDF and manifest hashes can differ solely because of absolute paths; compare source mesh and part hashes separately."]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commands", type=Path, required=True)
    parser.add_argument("--run-output", type=Path)
    parser.add_argument("--asset-root", type=Path, default=ROOT / "services/object_library_server/data")
    parser.add_argument("--cache-root", type=Path, default=ROOT / ".cache/collision")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    commands = args.commands.resolve()
    run_output = (args.run_output or commands.parent / "output").resolve()
    destination = args.output.resolve()
    if destination.exists():
        parser.error("Report already exists; choose a new --output path to preserve evidence")
    if destination.is_relative_to(run_output) or destination.is_relative_to(args.cache_root.resolve()):
        parser.error("Save the report outside run output and collision cache")
    report = build_report(commands, run_output, args.asset_root.resolve(), args.cache_root.resolve())
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(destination)


if __name__ == "__main__":
    main()
