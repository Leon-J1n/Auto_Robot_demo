"""Compare portable collision evidence without treating absolute paths as geometry."""
import argparse
from collections import Counter
import json
from pathlib import Path


def geometry(report):
    return {link["link_name"]: {
        "convex_part_count": link["convex_part_count"],
        "convex_part_sha256_multiset": dict(sorted(Counter(p["convex_part_sha256"] or "MISSING"
            for p in link["convex_parts"]).items())),
        "body_transform": link["body_transform"],
        "part_transforms": sorted(json.dumps({
            "geom": {k: v for k, v in p["attributes"].items() if k not in {"name", "mesh"}},
            "mesh": (p.get("mesh") or {}).get("mesh_attributes", {})}, sort_keys=True)
            for p in link["convex_parts"])} for link in report["runtime"]["links"]}


def sources(report):
    return {a["object_name"]: {"entrance_sha256": a.get("entrance", {}).get("sha256"),
        "robot_urdf_sha256": a.get("robot_urdf_sha256"), "scene_transform": a.get("scene_transform"),
        "meshes": [{k: v for k, v in m.items() if k != "path"} for m in a.get("source_mesh_sha256", [])]}
        for a in report["source_assets"]}


def compare(left, right):
    categories = {
        "task_input": (left["commands"]["sha256"], right["commands"]["sha256"]),
        "scene_input": (left["scene"]["sha256"], right["scene"]["sha256"]),
        "source_assets": (sources(left), sources(right)),
        "dependency_versions": (left["dependency_versions"], right["dependency_versions"]),
        "code_sha256": (left["code_sha256"], right["code_sha256"]),
        "decomposition_defaults": (left["decomposition_options"], right["decomposition_options"]),
        "runtime_geometry": (geometry(left), geometry(right)),
        "physics_exemptions": (left["runtime"]["collision_exemptions"], right["runtime"]["collision_exemptions"]),
        "declared_rules": (left["declared_collision_exemptions"], right["declared_collision_exemptions"]),
    }
    return {"categories": {k: {"equal": a == b, **({"left": a, "right": b} if a != b else {})}
                            for k, (a, b) in categories.items()},
            "limitations": ["Equal report categories do not attest historical dependency versions or dynamic planning rules.",
                "Mesh byte differences may include export ordering; equal hashes do not validate the transformation chain.",
                "Manifest identities and file integrity must also be reviewed in the original reports."]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = compare(json.loads(args.left.read_text(encoding="utf-8")), json.loads(args.right.read_text(encoding="utf-8")))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as target:
        json.dump(result, target, ensure_ascii=False, indent=2)
    for key, value in result["categories"].items():
        print(key, "EQUAL" if value["equal"] else "DIFFERENT")


if __name__ == "__main__":
    main()
