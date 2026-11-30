"""Generate candidate assets in a NEW directory using bundled production code.

This is a per-asset builder, not a scene compiler or runtime bundle loader.
The resulting artifacts require review before being used for motion planning.
"""
import argparse
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import platform
import sys
import types


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(jobs_file, asset_root, generator_root, output):
    jobs = json.loads(jobs_file.read_text(encoding="utf-8"))
    # Isolate imports from the full application. Load unchanged mesh.py and
    # robot_visual.py under a private package so their relative import works.
    package_name = "_collision_generation_snapshot"
    package = types.ModuleType(package_name)
    package.__path__ = [str(generator_root)]
    sys.modules[package_name] = package
    mesh = importlib.import_module(package_name + ".mesh")
    robot = importlib.import_module(package_name + ".robot_visual")
    approved_inputs = []
    seen = set()
    for job in jobs["jobs"]:
        name = job["id"]
        if name in seen:
            raise ValueError(f"Duplicate job id: {name}")
        seen.add(name)
        source = (asset_root / job["source"]).resolve()
        if not source.is_relative_to(asset_root.resolve()):
            raise ValueError("Source must stay inside --asset-root")
        if sha(source) != job["source_sha256"]:
            raise ValueError(f"Source hash mismatch: {name}")
        if job["kind"] not in {"robot", "mesh"}:
            raise ValueError(f"Unknown job kind: {job['kind']}")
        approved_inputs.append((job, source))
    output.mkdir(parents=True, exist_ok=False)
    dependencies = {"numpy", "scipy", "trimesh", "fast-simplification"}
    dependencies.update(job.get("options", {}).get("backend", "coacd") for job, _ in approved_inputs)
    metadata = {"status": "unreviewed_candidate", "python": platform.python_version(),
                "platform": platform.platform(), "jobs_sha256": sha(jobs_file),
                "generator_sha256": {p: sha(generator_root / p) for p in ("mesh.py", "robot_visual.py")},
                "dependency_versions": {p: importlib.metadata.version(p) for p in sorted(dependencies)}, "jobs": []}
    if 'cuacd' in dependencies:
        metadata['cuacd_build'] = mesh.decomposition_version('cuacd')
    try:
        for job, source in approved_inputs:
            if job["kind"] == "robot":
                target = robot.prepare_robot_visual_collisions(source, job.get("options"), cache_root=output / "cache")
                result = {"robot_urdf": target.relative_to(output).as_posix()}
            else:
                target = mesh.prepare_mesh(source, scale=job.get("scale", [1, 1, 1]),
                    settings=job.get("options"), cache_root=output / "cache")
                result = {"cache_key": target.key, "parts": [p.relative_to(output).as_posix() for p in target.parts]}
            metadata["jobs"].append({"input": job, "result": result})
    except Exception as exc:
        metadata.update(status="generation_failed", error=str(exc))
        raise
    finally:
        metadata["artifact_sha256"] = {p.relative_to(output).as_posix(): sha(p)
            for p in sorted(output.rglob("*")) if p.is_file()}
        (output / "generation_report.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", required=True, type=Path)
    parser.add_argument("--asset-root", required=True, type=Path)
    parser.add_argument("--generator-root", required=True, type=Path,
                        help="Directory containing the reviewed mesh.py and robot_visual.py snapshot")
    parser.add_argument("--output", required=True, type=Path, help="Must not exist")
    args = parser.parse_args()
    build(args.jobs.resolve(), args.asset_root.resolve(), args.generator_root.resolve(), args.output.resolve())


if __name__ == "__main__":
    main()
