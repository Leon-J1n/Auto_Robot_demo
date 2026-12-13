import base64
from io import BytesIO
import json
from pathlib import Path
import threading

from http.client import HTTPConnection
import numpy as np
from PIL import Image
import pytest
from scipy.spatial.transform import Rotation

from services.real_robot.planner import preview
from services.real_robot.receiver import Conflict, Sessions, create_server


def png(array):
    buf = BytesIO()
    Image.fromarray(array).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


@pytest.fixture
def brain():
    return json.loads((Path(__file__).parents[1] / "examples/brain.json").read_text())


@pytest.fixture
def event(brain):
    rgb = dict(mime_type="image/png", width_px=9, height_px=9)
    depth = dict(rgb, pixel_type="uint16", depth_scale_m=.001, aligned_to_rgb=True)
    robot = dict(id=1, name="single_arm", dof=6)
    gripper = dict(id=1, name="gripper_1", parent_arm_id=1)
    camera = dict(id=1, name="camera_1")
    tool = np.eye(4)
    tool[2, 3] = .06
    q = [-.1206197, .03136357, -.11255628, .11838568, .69741612, -.30253537]
    quat = [-.05830916, .86411849, -.05004706, .49738775]
    tcp = np.array([.0414422, .00193819, .1885377]) + Rotation.from_quat(quat).apply(tool[:3, 3])
    extrinsic = np.eye(4)
    extrinsic[:3, :3] = np.diag([1, -1, -1])
    extrinsic[:3, 3] = tcp + [0., 0., .51]

    def group(item):
        return dict(count=1, items=[item])

    config = dict(message_type="device_config",
                  robot=group(dict(robot, joint_limits_rad=[[-3.1, 3.1]] * 6)),
                  gripper=group(dict(gripper, tcp_to_flange=tool.tolist(), max_width_m=.07)),
                  camera=group(dict(camera, parent_arm_id=None, rgb=rgb, depth=depth,
                                    camera_to_robot_base_extrinsic_matrix=extrinsic.tolist(),
                                    intrinsic_matrix=[[100, 0, 4], [0, 100, 4], [0, 0, 1]])))
    obs = dict(message_type="observation", revision=1, task_description="test",
               robot=group(dict(robot, joint_positions_rad=q,
                                tcp_pose=dict(position_m=tcp.tolist(), quaternion_xyzw=quat))),
               gripper=group(dict(gripper, width_m=.04)),
               camera=group(dict(camera, rgb=dict(data_base64=png(np.zeros((9, 9, 3), dtype=np.uint8))),
                                 depth=dict(data_base64=png(np.full((9, 9), 500, dtype=np.uint16))))))
    return dict(message_type="developer_event", event_id="a"*32, task_key=brain["task_key"],
                recipient="atomic_action", event_type="task_started", observation_revision=1,
                result_revision=0, can_publish_plan=True, next_plan_revision=1,
                data=dict(device_config=config, observation=obs, result=None))


def test_motion(event, brain):
    r = preview(event, brain)
    assert r["status"] == "preview_ready", r
    assert r["ik_samples"] >= 4 and not r["submitted"] and not r["collision_checked"]
    assert r["joint_limits_rad"][5][1] == pytest.approx(2.0943951)
    steps = r["output"]["plan"]["steps"]
    assert [s["atomic_action"] for s in steps] == ["move_linear", "observe"]
    tcp = event["data"]["observation"]["robot"]["items"][0]["tcp_pose"]
    assert steps[0]["args"]["pose"][2] == pytest.approx(tcp["position_m"][2] + .02)


def test_pickup(event, brain):
    cmd = brain["task"]["commands"][0]
    cmd.update(skill_name="PickUp", parameters=dict(target=7, distance=.02))
    brain["task"]["commands"] = [cmd]
    brain["targets"] = [dict(target_id=7, camera_id=1, bbox_xyxy=[0, 0, 9, 9],
                             mask_png_base64=png(np.ones((9, 9), dtype=np.uint8)))]
    tcp = event["data"]["observation"]["robot"]["items"][0]["tcp_pose"]
    profile = dict(camera_id=1, surface_to_center_m=.01, approach_m=.02,
                   tcp_quaternion_xyzw=tcp["quaternion_xyzw"])
    assert preview(event, brain)["status"] == "failed"
    r = preview(event, brain, profile)
    assert r["status"] == "preview_ready", r
    assert r["targets"][0]["surface_base_m"][2] == pytest.approx(tcp["position_m"][2] + .01)
    assert [s["atomic_action"] for s in r["output"]["plan"]["steps"]] == [
        "release", "move_joint", "move_linear", "grasp", "move_linear", "observe"]
    cmd["parameters"]["grasp_force"] = 20
    assert "plan" not in preview(event, brain, profile)["output"]


@pytest.mark.parametrize("fault", ["limits", "pose", "depth", "bounds", "unreachable", "unsupported"])
def test_reject_bad_input(event, brain, fault):
    obs = event["data"]["observation"]
    if fault == "limits":
        obs["robot"]["items"][0]["joint_positions_rad"][5] = 2.5
    elif fault == "pose":
        obs["robot"]["items"][0]["tcp_pose"]["position_m"][2] += .1
    elif fault == "depth":
        obs["camera"]["items"][0]["depth"]["data_base64"] = png(np.ones((9, 9), dtype=np.uint8))
    elif fault == "bounds":
        brain["targets"] = [dict(target_id=1, camera_id=1, bbox_xyxy=[-1, 0, 4, 4])]
    elif fault == "unreachable":
        brain["task"]["commands"][0]["parameters"]["distance"] = .9
    else:
        brain["task"]["commands"][0]["skill_name"] = "Pour"
    result = preview(event, brain)
    assert result["output"]["output_type"] == "failed"
    assert "plan" not in result["output"]


@pytest.mark.parametrize("first", ["brain", "event"])
def test_join_restart_and_replay(tmp_path, event, brain, first):
    path = tmp_path / "test.db"
    s = Sessions(path)
    key = event["task_key"]
    s.accept(first, brain if first == "brain" else event)
    s.process_one()
    assert s.report(key)["status"].startswith("waiting_for")
    s.accept("event", event)
    s.accept("brain", brain)
    s.db.close()
    s = Sessions(path)
    try:
        assert s.process_one()
        assert s.report(key)["status"] == "preview_ready"
        s.accept("event", event)
        assert not s.process_one()
        with pytest.raises(Conflict):
            s.accept("brain", dict(brain, task=dict(brain["task"], request_id="changed")))
        feedback = dict(event, event_id="b"*32, event_type="execution_reported",
                        result_revision=1, next_plan_revision=2,
                        data=dict(event["data"], result=dict(message_type="result", revision=1, status="success",
                                  steps=[dict(atomic_action="observe", status="success", data=None)])))
        s.accept("event", feedback)
        s.process_one()
        assert s.report(key)["status"] == "waiting_for_fresh_observation"
    finally:
        s.db.close()


def test_wait_and_failed_feedback(event, brain):
    event.update(can_publish_plan=False, next_plan_revision=None)
    assert preview(event, brain)["status"] == "waiting_for_result"
    event.update(event_type="execution_reported", result_revision=1)
    event["data"]["result"] = dict(message_type="result", revision=1, status="failed",
                                    steps=[dict(atomic_action="grasp", status="failed", data=None)])
    assert preview(event, brain)["status"] == "execution_failed"


def test_new_observation_before_result(event, brain):
    s = Sessions(":memory:")
    key = event["task_key"]
    try:
        s.accept("event", event)
        s.accept("brain", brain)
        assert s.process_one()
        obs = dict(event["data"]["observation"], revision=2)
        update = dict(event, event_id="b"*32, event_type="observation_updated",
                      observation_revision=2, data=dict(event["data"], observation=obs),
                      can_publish_plan=False, next_plan_revision=None)
        s.accept("event", update)
        s.accept("brain", dict(brain, observation_revision=2))
        assert s.process_one()
        assert s.report(key)["status"] == "waiting_for_result"
        result = dict(message_type="result", revision=1, status="success",
                      steps=[dict(atomic_action=k, status="success", data=None)
                             for k in ("move_linear", "observe")])
        feedback = dict(update, event_id="c"*32, event_type="execution_reported",
                        result_revision=1, data=dict(update["data"], result=result),
                        can_publish_plan=True, next_plan_revision=2)
        s.accept("event", feedback)
        assert s.process_one()
        assert s.report(key)["output"]["plan"]["revision"] == 2
        with pytest.raises(Conflict):
            s.accept("event", dict(event, event_id="d"*32, result_revision=1,
                                   next_plan_revision=2, data=dict(event["data"], result=result)))
    finally:
        s.db.close()


def test_wrist_camera_and_depth_holes(event, brain):
    camera = event["data"]["device_config"]["camera"]["items"][0]
    camera["parent_arm_id"] = 1
    del camera["camera_to_robot_base_extrinsic_matrix"]
    camera["camera_to_end_extrinsic_matrix"] = np.eye(4).tolist()
    brain["targets"] = [dict(target_id=1, camera_id=1, bbox_xyxy=[0, 0, 9, 9])]
    report = preview(event, brain)
    np.testing.assert_allclose(np.array(report["cameras"][0]["base_from_camera"])[:3, 3],
                               [.0414422, .00193819, .1885377], atol=1e-6)
    event["data"]["observation"]["camera"]["items"][0]["depth"]["data_base64"] = png(
        np.zeros((9, 9), dtype=np.uint16))
    assert "insufficient" in preview(event, brain)["output"]["error"]["message"]


def test_http(event, brain):
    s = Sessions(":memory:")
    platform, token = "p"*32, "t"*32
    with create_server(("127.0.0.1", 0), s, platform, token) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            def request(path, body=None, headers=None):
                client = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    client.request("POST" if body else "GET", path, json.dumps(body) if body else None,
                                   {"Content-Type": "application/json", **(headers or {})})
                    response = client.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    client.close()

            headers = {"Authorization": "Bearer " + platform}
            assert request("/events", event)[0] == 401
            assert request("/events", event, headers)[0] == 422
            headers["X-Robots-Event-ID"] = event["event_id"]
            assert request("/events", event, headers)[0] == 202
            auth = {"Authorization": "Bearer " + token}
            assert request("/brain", brain, auth)[0] == 202
            assert s.process_one()
            status, report = request("/preview?task_key=" + brain["task_key"], headers=auth)
            assert status == 200 and report["status"] == "preview_ready"
        finally:
            server.shutdown()
            thread.join()
            s.db.close()
