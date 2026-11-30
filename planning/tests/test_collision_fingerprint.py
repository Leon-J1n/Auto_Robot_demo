"""Evidence handling must not mistake another host's assets for bundled data."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from demo.tools.collision_fingerprint import cache_inventory, runtime_geometry, source_assets


class CollisionFingerprintTests(unittest.TestCase):
    def test_copied_runtime_uses_bundled_alias_and_records_transforms(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            runtime = output / "runtime/mujoco"
            (runtime / "urdf_meshes").mkdir(parents=True)
            (runtime / "urdf_meshes/part.obj").write_bytes(b"copied convex part")
            (runtime / "scene.mjcf.xml").write_text('''<mujoco>
              <asset><mesh name="mesh" file="/other-host/cache/part.obj" scale="2 2 2"/></asset>
              <worldbody><body name="upper_arm_link" pos="0 1 0">
                <geom name="part" group="3" mesh="mesh" pos="1 0 0"/>
              </body></worldbody><contact><exclude body1="shoulder" body2="upper_arm_link"/></contact>
            </mujoco>''', encoding="utf-8")
            result = runtime_geometry(output)
            part = result["links"][0]["convex_parts"][0]
            self.assertEqual(part["convex_part_sha256"], hashlib.sha256(b"copied convex part").hexdigest())
            self.assertEqual(part["mesh"]["mesh_attributes"]["scale"], "2 2 2")
            self.assertEqual(part["attributes"]["pos"], "1 0 0")
            self.assertNotIn(["base", "upper_arm_link"], result["collision_exemptions"])

    def test_inventory_selects_evidence_and_exposes_corrupt_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for key in ("used", "unrelated"):
                folder = root / key
                folder.mkdir()
                (folder / "part.obj").write_bytes(b"changed")
                (folder / "manifest.json").write_text(json.dumps({
                    "identity": {}, "parts": [{"file": "part.obj", "sha256": key}]}), encoding="utf-8")
            runtime = {"links": [{"convex_parts": [{"convex_part_sha256": "used"}]}]}
            report = cache_inventory(root, runtime, root / "no-output")
            self.assertEqual([m["cache_key"] for m in report["matched_manifests"]], ["used"])
            file = report["matched_manifests"][0]["files"][0]
            self.assertNotEqual(file["actual_sha256"], file["expected_sha256"])

    def test_source_mesh_records_original_scale_and_origin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "robots/1"
            folder.mkdir(parents=True)
            (folder / "mesh.obj").write_bytes(b"original source")
            (folder / "robot_files.json").write_text('{"path":"robot.urdf"}', encoding="utf-8")
            (folder / "robot.urdf").write_text('''<robot><link name="upper_arm_link">
              <visual><origin xyz="1 2 3"/><geometry><mesh filename="mesh.obj" scale="0.1 0.2 0.3"/></geometry></visual>
            </link></robot>''', encoding="utf-8")
            scene = {"objects": [{"object_name_in_scene": "arm", "components": [
                {"component_type": "MetadataRef", "properties": {"type": "robot", "path": "$LIBRARY_SERVER/1"}}]}]}
            record = source_assets(scene, root)[0]
            self.assertEqual(record["robot_urdf_sha256"], hashlib.sha256((folder / "robot.urdf").read_bytes()).hexdigest())
            self.assertEqual(record["source_mesh_sha256"][0]["mesh_scale"], "0.1 0.2 0.3")
            self.assertEqual(record["source_mesh_sha256"][0]["origin"], {"xyz": "1 2 3"})


if __name__ == "__main__":
    unittest.main()
