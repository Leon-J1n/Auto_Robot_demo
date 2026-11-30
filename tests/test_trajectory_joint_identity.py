from execution.output.trajectory_export import _frame_pose


def _driver(sequence, *, role=None):
    value = {"joint_sequence": list(sequence),
             "initial_joint_positions_rad": {joint: 0.0 for joint in sequence}}
    if role is not None:
        value["role"] = role
    return {"component_type": "RobotDriver", "properties": value}


def _component(kind, properties):
    return {"component_type": kind, "properties": properties}


def test_final_replay_frame_uses_exact_publication_state(tmp_path):
    import json
    from execution.output.trajectory_export import append_final_frame
    path = tmp_path / 'frames.jsonl'
    state = {'joints': [.123456789], 'scene_driver_joints': {'2': {'j': .123456789}}}
    assert append_final_frame(path, state, 0) == 0
    assert not path.exists()
    path.write_text('{"frame_index": 0, "joints": [0.12345]}\n')
    assert append_final_frame(path, state, 1) == 2
    last = json.loads(path.read_text().splitlines()[-1])
    assert last['joints'] == state['joints']
    assert last['scene_driver_joints'] == state['scene_driver_joints']
    assert last['substep'] == 'final_state'


def test_passive_joint_frames_require_object_namespace():
    driver = {'joint_sequence': ['slide']}
    state = {'mechanisms': {'slide': {'joint_position': .8},
                            'cabinet_a__slide': {'joint_position': .2}}}
    ids = {'cabinet_a': 7, 'cabinet_b': 8}
    assert _frame_pose(state, 'cabinet_a', 2, 3, ids, driver)[0] == .2
    assert _frame_pose(state, 'cabinet_b', 2, 3, ids, driver) is None


def test_seven_axis_robot_uses_all_seven_pose_values_and_gripper_stays_separate(tmp_path):
    from execution.output.trajectory_export import validate_traj, write_traj

    arm = {"object_id_in_scene": 2, "object_name_in_scene": "Nero",
           "components": [_component("MetadataRef", {"type": "robot"}),
                          _driver([f"joint{i}" for i in range(1, 8)])]}
    gripper = {"object_id_in_scene": 3, "object_name_in_scene": "Gripper",
               "components": [_component("MetadataRef", {"type": "robot"}),
                              _component("RobotAttachment", {"parent_object_id": 2}),
                              _driver(["gripper_joint"])]}
    scene = {"objects": [arm, gripper]}
    joints = [float(i) for i in range(1, 8)]
    frames = [{"frame_index": 0, "joints": joints,
               "scene_driver_joints": {"3": {"gripper_joint": 0.4}},
               "objects": {"Nero": {"position": [0, 0, 0], "quaternion_xyzw": [0, 0, 0, 1]},
                            "Gripper": {"position": [0, 0, 0], "quaternion_xyzw": [0, 0, 0, 1]}}}]
    path = tmp_path / "nero.traj"
    write_traj(path, scene, frames, initial_joints=joints)
    report = validate_traj(path)
    by_id = {item["object_id"]: item for item in report["objects"]}
    assert by_id[2]["pose_dim"] == 7
    assert by_id[2]["default_pose"] == joints
    assert by_id[3]["pose_dim"] == 1
    assert report["version"] == 3


def _samples(path, track):
    import numpy as np
    data = path.read_bytes()
    return np.concatenate([np.frombuffer(data, dtype="<f4", count=seg["frame_count"] * track["pose_dim"],
                           offset=seg["data_offset"]).reshape(-1, track["pose_dim"])
                           for seg in track["segments"]])


def test_v3_tracks_joint_order_zero_return_gaps_and_command_pause(tmp_path):
    import numpy as np
    from execution.output.trajectory_export import validate_traj, write_traj
    names = [f"j{i}" for i in range(8)]
    scene = {"objects": [
        {"object_id_in_scene": 5, "object_name_in_scene": "arm", "components": [
            _component("MetadataRef", {"type": "robot"}), _driver(names)]},
        {"object_id_in_scene": 6, "object_name_in_scene": "tool", "components": [
            _component("RobotAttachment", {"parent_object_id": 5}), _driver(["a", "b"])]}]}
    frames = [
        {"frame_index": 0, "command_id": "move", "joints": list(reversed(range(1, 9))),
         "joint_names": list(reversed(names)), "scene_driver_joints": {"6": {"b": .2, "a": .1}},
         "objects": {"arm": {"position": [1, 0, 0], "quaternion_xyzw": [0, 0, 0, 1]}}},
        {"frame_index": 2, "command_id": "home", "joints": [0] * 8},
        {"frame_index": 3, "command_id": "home", "joints": [0] * 8}]
    path = write_traj(tmp_path / "v3.traj", scene, frames, initial_joints=[0] * 8, fps=2, pause_seconds=.5)
    report = validate_traj(path)
    tracks = {(t["object_id"], t["track_type"]): t for t in report["objects"]}
    assert report["version"] == 3 and report["object_count"] == 2 and report["track_count"] == 3
    arm = tracks[5, 0]
    assert arm["pose_dim"] == 8
    np.testing.assert_allclose(_samples(path, arm), [list(range(1, 9))] * 3 + [[0] * 8] * 3)
    assert [(s["start_frame"], s["frame_count"], s["step_count"]) for s in arm["segments"]] == [(0, 3, 1), (3, 3, 2)]
    np.testing.assert_allclose(_samples(path, tracks[6, 0]), [[.1, .2]] * 6)
    assert tracks[6, 0]["pose_dim"] == 2
    np.testing.assert_allclose(_samples(path, tracks[5, 1])[:, 0], [1] * 6)


def test_v3_pose_tracks_are_parent_local_and_stationary_objects_are_omitted(tmp_path):
    import numpy as np
    from execution.output.trajectory_export import validate_traj, write_traj
    scene = {"objects": [
        {"object_id_in_scene": 2, "object_name_in_scene": "arm", "components": [
            _component("MetadataRef", {"type": "robot"}), _driver(["j"])]},
        {"object_id_in_scene": 7, "object_name_in_scene": "child", "components": [
            _component("Transform", {"parent": 2})]},
        {"object_id_in_scene": 8, "object_name_in_scene": "fixed", "components": []}]}
    frames = [{"frame_index": 0, "joints": [0], "objects": {
        "arm": {"position": [1, 0, 0], "quaternion_xyzw": [0, 0, 2**-.5, 2**-.5]},
        "child": {"position": [1, 2, 0], "quaternion_xyzw": [0, 0, 2**-.5, 2**-.5]}}}]
    path = write_traj(tmp_path / "local.traj", scene, frames, initial_joints=[0], pause_seconds=0)
    report = validate_traj(path)
    tracks = {(t["object_id"], t["track_type"]): t for t in report["objects"]}
    assert all(t["object_id"] != 8 for t in report["objects"])
    assert tracks[7, 1]["parent_id"] == 2
    np.testing.assert_allclose(_samples(path, tracks[7, 1])[0], [2, 0, 0, 0, 0, 0, 1], atol=1e-6)


def test_v3_validation_rejects_corrupt_data_and_keeps_v2_support(tmp_path):
    import struct
    import pytest
    from pathlib import Path
    from execution.output.trajectory_export import validate_traj
    root = Path(__file__).resolve().parents[1]
    assert validate_traj(root / "services/webeditor/tests/fixtures/robot_grasp.traj")["version"] == 2
    sample = root / "services/webeditor/examples/traj_v3_demo.traj"
    assert validate_traj(sample)["version"] == 3
    raw = bytearray(sample.read_bytes())
    struct.pack_into("<I", raw, 44, 9)
    bad = tmp_path / "bad.traj"
    bad.write_bytes(raw)
    with pytest.raises(ValueError, match="track type"):
        validate_traj(bad)
    bad.write_bytes(sample.read_bytes()[:-1])
    with pytest.raises(ValueError, match="data range"):
        validate_traj(bad)


def test_v3_export_rejects_wrong_joint_width_and_nonfinite_values(tmp_path):
    import pytest
    from execution.output.trajectory_export import write_traj
    scene = {"objects": [{"object_id_in_scene": 2, "object_name_in_scene": "arm", "components": [
        _component("MetadataRef", {"type": "robot"}), _driver(["j1", "j2"])]}]}
    for joints, error in [([1], "width mismatch"), ([1, float("nan")], "finite")]:
        with pytest.raises(ValueError, match=error):
            write_traj(tmp_path / "bad.traj", scene, [{"frame_index": 0, "joints": joints}], initial_joints=[0, 0])
