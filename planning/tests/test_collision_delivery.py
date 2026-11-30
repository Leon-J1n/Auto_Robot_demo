import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from demo.tools.compare_collision_fingerprints import compare
from demo.tools.generate_collision_assets import build

ROOT = Path(__file__).resolve().parents[2]


class CollisionDeliveryTests(unittest.TestCase):
    def test_isolated_generation_and_refusal_to_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cube.obj"
            source.write_text("""v 0 0 0
v 1 0 0
v 1 1 0
v 0 1 0
v 0 0 1
v 1 0 1
v 1 1 1
v 0 1 1
f 1 3 2
f 1 4 3
f 5 6 7
f 5 7 8
f 1 2 6
f 1 6 5
f 2 3 7
f 2 7 6
f 3 4 8
f 3 8 7
f 4 1 5
f 4 5 8
""", encoding="utf-8")
            before = source.read_bytes()
            jobs = root / "jobs.json"
            jobs.write_text(json.dumps({"jobs": [{"id": "cube", "kind": "mesh", "source": "cube.obj",
                "source_sha256": hashlib.sha256(before).hexdigest(), "scale": [2, 1, 1]}]}), encoding="utf-8")
            output = root / "new-candidate"
            build(jobs, root, ROOT / "collision/assets", output)
            report = json.loads((output / "generation_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "unreviewed_candidate")
            self.assertTrue(report["jobs"][0]["result"]["parts"])
            self.assertEqual(source.read_bytes(), before)
            with self.assertRaises(FileExistsError):
                build(jobs, root, ROOT / "collision/assets", output)
            job = json.loads(jobs.read_text(encoding="utf-8"))
            job["jobs"][0]["source_sha256"] = "wrong"
            jobs.write_text(json.dumps(job), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Source hash mismatch"):
                build(jobs, root, ROOT / "collision/assets", root / "bad-input")
            self.assertFalse((root / "bad-input").exists())

    def test_comparison_ignores_paths_but_detects_geometry_change(self):
        report = {"commands": {"sha256": "task"}, "scene": {"sha256": "scene"},
            "source_assets": [{"object_name": "Apple", "entrance": {"sha256": "source"},
                               "source_mesh_sha256": [{"path": "C:/asset.obj", "sha256": "mesh"}]}],
            "dependency_versions": {}, "code_sha256": {}, "decomposition_options": {},
            "declared_collision_exemptions": [], "runtime": {"collision_exemptions": [], "links": [
                {"link_name": "Apple", "convex_part_count": 1, "body_transform": {}, "convex_parts": [
                    {"convex_part_sha256": "part", "attributes": {"mesh": "host_alias"}, "mesh": {}}]}]}}
        other = copy.deepcopy(report)
        other["source_assets"][0]["source_mesh_sha256"][0]["path"] = "/other/asset.obj"
        self.assertTrue(all(c["equal"] for c in compare(report, other)["categories"].values()))
        other["runtime"]["links"][0]["convex_parts"][0]["convex_part_sha256"] = "changed"
        self.assertFalse(compare(report, other)["categories"]["runtime_geometry"]["equal"])


if __name__ == "__main__":
    unittest.main()
