from types import SimpleNamespace

import mujoco
import numpy as np

from demo.collision.grasp_collision import GraspCollisionChecker
from demo.interaction.grasp_depth_search import floor_fallback_candidates
from demo.interaction.table_clearance import validate_grasp_geometry


def test_grasp_checks_share_the_requested_table_clearance():
    model = mujoco.MjModel.from_xml_string("""<mujoco><worldbody>
      <body name="WorkTable"><geom type="box" size=".2 .2 .02" pos="0 0 -.02"/></body>
      <body name="robotiq_2f85_pad" pos="0 0 .018">
        <joint name="robotiq_2f85_right_driver_joint"/>
        <geom name="pad" type="sphere" size=".01"/><site name="tcp"/>
      </body></worldbody></mujoco>""")
    data = mujoco.MjData(model)
    mujoco.mj_kinematics(model, data)
    pose = np.eye(4)
    site = model.site('tcp').id
    pose[:3, 3] = data.site_xpos[site]
    runtime = SimpleNamespace(model=model, data=data, qpos_indices=[],
                              gripper_controller=SimpleNamespace(maximum_width=.085))
    checker = SimpleNamespace(backend=runtime, tcp_site_id=site, tool_geoms={model.geom('pad').id},
                              _tool_environment_pairs=np.empty((0, 2), dtype=int),
                              check=lambda *args, **kwargs: SimpleNamespace(in_collision=False, contacts=[]))
    candidate = dict(world_from_grasp=pose, world_from_control=pose, grasp_depth_offset_m=0.)
    for margin, expected in [(.003, True), (.012, False)]:
        hit = GraspCollisionChecker.check_gripper_pose(checker, pose, safety_distance=margin,
                                                       gripper_width=.08, floor_z=0.)
        assert (not hit.in_collision) == expected
        geometry = validate_grasp_geometry(checker, [], 0., safety_distance=margin)
        assert geometry['success'] == expected
        assert geometry['table_clearance']['open_width_m'] == .085
        assert geometry['table_clearance']['table_floor_z_m'] == margin
        fallback, = floor_fallback_candidates({'candidates': [candidate]}, checker, [],
                                               safety_distance=margin)
        assert np.isclose(fallback['world_from_control'][2][3] - .01, margin + .003)
