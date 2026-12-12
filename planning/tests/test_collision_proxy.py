"""Shared-proxy geometry, conservative filtering, cache and policy tests."""
from copy import deepcopy
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from xml.etree.ElementTree import Element
import json
import tempfile
import unittest
from unittest.mock import patch

import mujoco
import numpy as np

from collision.proxy import PlanningProxy, _cover_box, _cover_convex_mesh, simplify_snapshot
from libraries.curobo.conversion.runtime import convert_runtime


def geometry(ident, body, *, robot=False, kind='box', size=(.1,.1,.1), center=(0,0,0), name=None):
    pose = np.eye(4); pose[:3,3] = center
    return dict(id=ident, body=body, robot=robot, kind=kind, size=list(size),
                matrix=pose.tolist(), body_name=name or f'body_{body}', name=f'g_{ident}')


def snapshot(geoms, allowed=(), overrides=()):
    return dict(schema_version=1, geometries=geoms,
        body_world={str(g['body']):np.eye(4).tolist() for g in geoms},
        policy=dict(schema_version=1, safety_distance=.003, avoid_collision=True,
                    fingerprint='source', allowed_pairs=list(allowed), distance_overrides=list(overrides),
                    arm_environment_pairs=[], held_name=None, initial_clearance_pairs=[]))


class ProxyGeometryTests(unittest.TestCase):
    def test_runtime_export_identifies_the_arm_from_urdf(self):
        from libraries.curobo.runtime_policy import export_runtime
        from planning.tests.test_curobo_policy import scene

        with scene() as (runtime, checker, _), tempfile.TemporaryDirectory() as directory:
            runtime.resources.robot_xml = Element('robot', name='UR3')
            runtime.resources.robot_object = {'object_name_in_scene': 'renamed_arm'}
            raw = export_runtime(runtime, checker, {'safety_distance': .003}, directory)
            self.assertEqual(simplify_snapshot(raw)['planning_proxy']['arm_profile'], 'ur3')

    def test_legacy_snapshot_uses_profile_overrides_and_excludes_payload(self):
        import trimesh

        with tempfile.TemporaryDirectory() as directory:
            mesh = Path(directory) / 'convex.obj'
            trimesh.Trimesh(vertices=np.vstack((np.zeros(3), np.eye(3) * .03)),
                            faces=[[0, 2, 1], [0, 1, 3], [0, 3, 2], [1, 2, 3]]).export(mesh)
            arm = geometry(0, 1, robot=True, kind='mesh', name='upper_arm_link')
            arm.update(name='upper_arm_link_visual_collision_2', file_path=str(mesh))
            payload = {**arm, 'id': 1, 'body': 2}
            raw = snapshot([arm, payload], overrides=[[0, 1, .005]])
            conservative = simplify_snapshot(dict(raw, arm_model='unknown', payload_bodies=[2]))
            for model in ('ur3', 'ur5', 'ur10', 'piper', 'nero'):
                with self.subTest(model=model):
                    result = simplify_snapshot(dict(raw, arm_model=model, payload_bodies=[2]))
                    self.assertEqual(result['planning_proxy']['arm_profile'], model)
                    self.assertEqual(result['geometries'][1], conservative['geometries'][1])
                    self.assertEqual(result['policy']['allowed_pairs'], conservative['policy']['allowed_pairs'])
                    self.assertEqual(result['policy']['distance_overrides'], [[0, 1, .005]])
                    self.assertEqual(result['geometries'][0] != conservative['geometries'][0], model.startswith('ur'))
            self.assertIsNone(conservative['planning_proxy']['arm_profile'])

    def test_runtime_membership_refines_arm_and_payload_without_refitting_unlisted_tool(self):
        import trimesh

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'part.obj'
            trimesh.convex.convex_hull([[0., 0., 0.], [.06, 0., 0.], [0., .04, 0.],
                                       [.01, .02, .05]]).export(path)
            geoms = [geometry(i, i + 1, robot=True, kind='mesh', name=name)
                     for i, name in enumerate(('base', 'forearm', 'wrist', 'custom_tool', 'load'))]
            for g in geoms:
                g['file_path'] = str(path)
            legacy = snapshot(geoms, overrides=[[1, 3, .008]])
            raw = dict(legacy, arm_model='unlisted', arm_bodies=[1, 2, 3], payload_bodies=[5])
            cache = {}
            previous = simplify_snapshot(legacy, point_cache=cache)
            result = simplify_snapshot(raw, point_cache=cache, geometry_template=previous)
            for i in range(5):
                self.assertEqual(previous['geometries'][i] != result['geometries'][i], i in (0, 1, 2, 4))
            self.assertEqual(result, simplify_snapshot(raw))
            self.assertEqual(result['policy']['distance_overrides'], [[1, 3, .008]])
            self.assertEqual(result['policy']['safety_distance'], .003)

    def test_payload_preserves_separate_solids_in_one_policy_group(self):
        pieces = [geometry(i, 5, robot=True, center=(x, 0., 0.), size=(.02, .015, .01))
                  for i, x in enumerate((-.10, .10))]
        raw = dict(snapshot(pieces, allowed=[(0, 1)]), payload_bodies=[5], arm_bodies=[])
        fitted = simplify_snapshot(raw)['geometries']
        self.assertEqual(len(fitted), 1)
        centers = np.array([ball['center'] for ball in fitted[0]['spheres']])
        radii = np.array([ball['radius'] for ball in fitted[0]['spheres']])
        self.assertGreater((np.linalg.norm(centers, axis=1) - radii).min(), .05)
        grid = np.array(list(product(*[np.linspace(-r, r, 11) for r in pieces[0]['size']])))
        for piece in pieces:
            points = grid + np.array(piece['matrix'])[:3, 3]
            distances = np.linalg.norm(points[:, None, :] - centers, axis=-1) - radii
            self.assertLessEqual(distances.min(axis=1).max(), 1.e-10)

    def test_arm_primitive_surfaces_and_solid_remain_covered_in_link_coordinates(self):
        from scipy.spatial.transform import Rotation

        directions = np.array(list(product(np.linspace(-1, 1, 9), repeat=3)))
        directions = directions[np.max(abs(directions), axis=1) == 1]
        unit = directions / np.linalg.norm(directions, axis=1)[:, None]
        angle = np.linspace(0., 2 * np.pi, 65)
        rotation = Rotation.from_rotvec([.3, -.6, .2]).as_matrix()
        offset = np.array([.11, -.07, .21])
        for kind in ('box', 'ellipsoid', 'cylinder', 'capsule', 'sphere'):
            with self.subTest(kind=kind):
                size = np.array([.052, .075, .032])
                if kind == 'box':
                    surface = directions * size
                elif kind == 'ellipsoid':
                    surface = unit * size
                elif kind == 'sphere':
                    surface = unit * size[0]
                else:
                    rim = size[0] * np.column_stack((np.cos(angle), np.sin(angle)))
                    surface = np.vstack([np.column_stack((rim, np.full(len(rim), z)))
                                         for z in np.linspace(-size[1], size[1], 17)])
                    if kind == 'capsule':
                        caps = unit * size[0]
                        caps[:, 2] += np.sign(caps[:, 2]) * size[1]
                        surface = np.vstack((surface, caps))
                geom = geometry(0, 1, robot=True, kind=kind, size=size, center=offset)
                transform = np.array(geom['matrix'])
                transform[:3, :3] = rotation
                geom['matrix'] = transform.tolist()
                raw = dict(snapshot([geom]), arm_bodies=[1])
                spheres = simplify_snapshot(raw)['geometries'][0]['spheres']
                centers = np.array([s['center'] for s in spheres])
                radii = np.array([s['radius'] for s in spheres])
                for scale in (0., .5, .9, 1.):
                    points = (surface * scale) @ rotation.T + offset
                    distances = np.linalg.norm(points[:, None] - centers, axis=-1)
                    self.assertTrue(np.all((distances <= radii + 1.e-10).any(axis=1)))

    def test_convex_cover_keeps_interior_and_discards_empty_box_corners(self):
        import trimesh
        from scipy.spatial.transform import Rotation

        vertices = np.vstack((np.zeros(3), np.eye(3) * .08))
        hull = trimesh.convex.convex_hull(vertices)
        with tempfile.TemporaryDirectory() as directory:
            mesh = Path(directory) / 'convex.obj'
            hull.export(mesh)
            transform = np.eye(4)
            transform[:3, :3] = Rotation.from_rotvec([0., 0., .62]).as_matrix()
            transform[:3, 3] = [.1, .2, .3]
            spheres = _cover_convex_mesh(dict(kind='mesh', size=[.08] * 3,
                                           file_path=str(mesh), matrix=transform), .02, {})
        centers = np.array([sphere['center'] for sphere in spheres])
        radii = np.array([sphere['radius'] for sphere in spheres])
        weights = np.asarray([values for values in product(range(11), repeat=3) if sum(values) <= 10]) / 10
        points = (weights * .08) @ transform[:3, :3].T + transform[:3, 3]
        distances = np.linalg.norm(points[:, None] - centers, axis=-1)
        self.assertTrue(np.all((distances <= radii + 1.e-10).any(axis=1)))
        self.assertLess(len(spheres), len(_cover_box(np.zeros(3), np.full(3, .08), .02)))

    def test_clipped_spheres_cover_the_solid_and_reduce_sloped_face_overhang(self):
        import trimesh
        from scipy.spatial.transform import Rotation

        # A thin, skewed tetrahedron exercises both signs of the plane normals.
        vertices = np.array([[0., 0., 0.], [.09, .01, .02],
                             [.02, .07, .01], [.04, .03, .035]])
        transform = np.eye(4)
        transform[:3, :3] = Rotation.from_rotvec([.25, -.32, .62]).as_matrix()
        transform[:3, 3] = [.1, .2, .3]
        with tempfile.TemporaryDirectory() as directory:
            mesh = Path(directory) / 'sloped.obj'
            trimesh.convex.convex_hull(vertices).export(mesh)
            geom = dict(kind='mesh', size=[1.] * 3, file_path=str(mesh), matrix=transform)
            cache = {}
            whole = _cover_convex_mesh(geom, .015, cache)
            clipped = _cover_convex_mesh(geom, .015, cache, clip_cells=True)

        world = vertices @ transform[:3, :3].T + transform[:3, 3]
        weights = np.array([w for w in product(range(17), repeat=3) if sum(w) <= 16]) / 16
        samples = world[0] + weights @ (world[1:] - world[0])
        centers = np.array([s['center'] for s in clipped])
        radii = np.array([s['radius'] for s in clipped])
        distances = np.linalg.norm(samples[:, None] - centers, axis=-1)
        self.assertTrue(np.all((distances <= radii + 1.e-10).any(axis=1)))

        # Compare the furthest sphere surface along the base face's outward normal.
        normal = np.cross(world[1] - world[0], world[2] - world[0])
        normal /= np.linalg.norm(normal)
        if normal @ (world[3] - world[0]) > 0:
            normal = -normal
        def overhang(spheres):
            return max((s['center'] - world[0]) @ normal + s['radius'] for s in spheres)

        self.assertLess(overhang(clipped), overhang(whole) - .001)

    def test_repeated_gripper_geometry_reuses_mesh_vertices(self):
        import trimesh
        from collision.proxy import _gripper_spheres
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'gripper.obj'
            trimesh.creation.box(extents=(.02, .03, .04)).export(path)
            geom = dict(kind='mesh', size=[1, 1, 1], file_path=str(path), matrix=np.eye(4).tolist())
            cache = {}
            with patch('trimesh.load', wraps=trimesh.load) as load:
                first = _gripper_spheres(geom, {}, cache)
                shifted = deepcopy(geom)
                shifted['matrix'][0][3] = .1
                second = _gripper_spheres(shifted, {}, cache)
                self.assertEqual(load.call_count, 1)
            np.testing.assert_allclose(np.array([s['center'] for s in second]) -
                                       np.array([s['center'] for s in first]),
                                       np.tile([.1, 0, 0], (len(first), 1)))
            with patch('trimesh.load', wraps=trimesh.load) as load:
                trimesh.creation.box(extents=(.04, .03, .04)).export(path)
                _gripper_spheres(geom, {}, cache)
                self.assertEqual(load.call_count, 1)

    def test_box_cover_contains_entire_cells(self):
        low, high = np.array([-.025,-.016,-.01]), np.array([.025,.016,.01])
        spheres = _cover_box(low, high, .02)
        centers = np.array([s['center'] for s in spheres])
        radii = np.array([s['radius'] for s in spheres])
        for point in product(*[np.linspace(a,z,13) for a,z in zip(low,high)]):
            self.assertTrue(np.any(np.linalg.norm(centers-point,axis=1) <= radii+1.e-12))

    def test_merges_only_equivalent_policy_rows_and_preserves_thresholds(self):
        geoms = [geometry(10,1,robot=True), geometry(11,1,robot=True,center=(.1,0,0)), geometry(12,2)]
        raw = snapshot(geoms, allowed=[[10,11]])
        self.assertEqual(len(simplify_snapshot(raw)['geometries']),2)
        raw['policy']['allowed_pairs'].append([10,12])
        result = simplify_snapshot(raw)
        self.assertEqual(len(result['geometries']),3)
        self.assertIn([0,2],result['policy']['allowed_pairs'])
        self.assertNotIn([1,2],result['policy']['allowed_pairs'])
        raw['policy']['distance_overrides'] = [[11,12,-.001]]
        self.assertIn([1,2,-.001],simplify_snapshot(raw)['policy']['distance_overrides'])

    def test_reused_geometry_rebuilds_if_new_policy_splits_a_group(self):
        geoms = [geometry(10, 1, robot=True), geometry(11, 1, robot=True, center=(.1, 0, 0)), geometry(12, 2)]
        raw = snapshot(geoms, allowed=[[10, 11]])
        template = simplify_snapshot(raw)
        changed = deepcopy(raw)
        changed['policy']['allowed_pairs'].append([10, 12])
        actual = simplify_snapshot(changed, geometry_template=template)
        fresh = simplify_snapshot(changed)
        self.assertEqual(actual, fresh)

    def test_open_container_slabs_cover_parts_without_filling_center(self):
        geoms=[geometry(0,1,robot=True,kind='sphere',size=(.01,0,0),center=(0,0,1))]
        specs=[((0,0,-.1),(.2,.15,.01)), ((-.2,0,0),(.01,.15,.1)),
               ((.2,0,0),(.01,.15,.1)), ((0,-.15,0),(.2,.01,.1)), ((0,.15,0),(.2,.01,.1))]
        for i,(center,size) in enumerate(specs,1):
            geoms.append(geometry(i,2,center=center,size=size,name='Tray'))
        result=simplify_snapshot(snapshot(geoms))
        world=[g for g in result['geometries'] if not g['robot']]
        self.assertEqual(len(world),5)
        self.assertFalse(any(np.all(np.abs(np.asarray(g['matrix'])[:3,3]) <= g['size']) for g in world))
        for source in geoms[1:]:
            proxy=next(g for g in world if source['id'] in g['source_geoms'])
            center=np.asarray(proxy['matrix'])[:3,3]
            for signs in product((-1,1),repeat=3):
                corner=np.asarray(source['matrix'])[:3,3]+np.asarray(source['size'])*signs
                self.assertTrue(np.all(np.abs(corner-center) <= np.asarray(proxy['size'])+1.e-12))

    def test_unnamed_world_obstacle_preserves_clearance_and_source_coverage(self):
        from scipy.spatial.transform import Rotation

        arm = geometry(0, 1, robot=True)
        solids = []
        rotation = Rotation.from_euler('z', .57).as_matrix()
        for ident, y in enumerate((-.06, .06), 1):
            solid = geometry(ident, 2, size=(.15, .008, .012), name='fixture')
            pose = np.eye(4)
            pose[:3, :3] = rotation
            pose[:3, 3] = rotation @ [0., y, 0.]
            solid['matrix'] = pose.tolist()
            solids.append(solid)
        raw = snapshot([arm, *solids])
        template = simplify_snapshot(raw)
        boxes = [box for box in template['geometries'] if not box['robot']]
        self.assertEqual(sorted(box['source_geoms'] for box in boxes), [[1], [2]])
        for box in boxes:
            local = np.array(box['local_matrix'])
            half = np.array(box['size'])
            solid = solids[box['source_geoms'][0] - 1]
            corners = np.array(list(product((-1, 1), repeat=3))) * solid['size']
            transform = np.linalg.solve(local, solid['matrix'])
            self.assertTrue(np.all(np.abs(corners @ transform[:3, :3].T + transform[:3, 3]) <= half))
            self.assertAlmostEqual(float(half.prod()), float(np.prod(solid['size'])), places=8)
            self.assertTrue(np.any(np.abs(local[:3, 3] @ local[:3, :3]) > half))

        moved = deepcopy(raw)
        mount = np.eye(4)
        mount[:3, :3] = Rotation.from_euler('xy', [.4, -.2]).as_matrix()
        mount[:3, 3] = [1., .2, .3]
        moved['body_world']['2'] = mount.tolist()
        for geom in moved['geometries'][1:]:
            geom['matrix'] = (mount @ geom['matrix']).tolist()
        refreshed = simplify_snapshot(moved, geometry_template=template)['geometries'][1:]
        for old, new in zip(boxes, refreshed):
            np.testing.assert_allclose(new['matrix'], mount @ np.array(old['local_matrix']))

    def test_many_world_parts_are_all_covered_within_each_policy_group_budget(self):
        from collision.environment_boxes import MAX_BOXES_PER_GROUP

        arm = geometry(0, 1, robot=True)
        parts = [geometry(i + 1, 2, size=(.01, .01, .01),
                          center=(i * .04, .1 * (i % 2), .06 * (i % 3))) for i in range(60)]
        result = simplify_snapshot(snapshot([arm, *parts], overrides=[[0, 1, .009]]))
        boxes = result['geometries'][1:]
        special = next(box for box in boxes if 1 in box['source_geoms'])
        self.assertEqual(special['source_geoms'], [1])
        self.assertEqual(result['policy']['distance_overrides'], [[0, special['id'], .009]])
        self.assertGreater(len(boxes), 2)
        self.assertLessEqual(len(boxes) - 1, MAX_BOXES_PER_GROUP)
        self.assertEqual(sorted(i for box in boxes for i in box['source_geoms']), list(range(1, 61)))
        for box in boxes:
            local = np.asarray(box['local_matrix'])
            for i in box['source_geoms']:
                corners = np.array(list(product((-1, 1), repeat=3))) * parts[i - 1]['size']
                corners += np.asarray(parts[i - 1]['matrix'])[:3, 3]
                self.assertTrue(np.all(np.abs((corners - local[:3, 3]) @ local[:3, :3]) <= box['size']))

    def test_unknown_geometry_fails_instead_of_omitting_it(self):
        with self.assertRaisesRegex(ValueError,'No conservative'):
            simplify_snapshot(snapshot([geometry(0,1,robot=True,kind='plane')]))

    def test_gripper_template_asset_is_finite_and_positive(self):
        data=json.loads(Path('collision/proxies/robotiq_2f85.json').read_text())
        self.assertEqual(data['schema_version'],1)
        self.assertGreater(len(data['templates']),0)
        for template in data['templates'].values():
            for sphere in template['spheres']:
                self.assertEqual(len(sphere['center']),3)
                self.assertTrue(np.isfinite([*sphere['center'],sphere['radius']]).all())
                self.assertGreater(sphere['radius'],0)


class ProxyQueryTests(unittest.TestCase):
    def setUp(self):
        xml='<mujoco><worldbody><body name="base">'
        for i in range(6):
            xml+=f'<body name="link{i}"><joint name="j{i}" type="hinge" axis="0 0 1" range="-180 180"/><inertial pos="0 0 0" mass="1" diaginertia="1 1 1"/>'
        xml+='<site name="tcp"/><geom name="robot" type="sphere" size=".05" pos="1 0 0"/>'+'</body>'*7
        xml+='<body name="obstacle" pos="0 1 0"><geom name="box" type="box" size=".05 .05 .1"/></body></worldbody></mujoco>'
        self.xml=xml
        model=mujoco.MjModel.from_xml_string(xml)
        data=mujoco.MjData(model); mujoco.mj_kinematics(model,data)
        self.runtime=SimpleNamespace(model=model,data=data,qpos_indices=np.arange(6),joint_ids=np.arange(6),
            joint_limits=np.tile([-np.pi,np.pi],(6,1)), joint_names=[f'j{i}' for i in range(6)],
            gripper_controller=SimpleNamespace(held_name=None,mode='attached',relative_pose=np.eye(4)),object_ids={},
            get_joint_positions=lambda:data.qpos.copy())
        self.runtime.base_id=1
        self.checker=SimpleNamespace(backend=self.runtime, robot_bodies=set(range(1,8)), tcp_site_id=0)
        self.proxy=PlanningProxy(self.checker)
        self.checker.planning_proxy=self.proxy
        self.allow=False
        from libraries.curobo.runtime_policy import export_runtime
        def exported(*args, **kwargs):
            if kwargs.get('_template') is not None:
                return export_runtime(*args, **kwargs)
            return self.raw(kwargs.get('gripper_width'), args[2].get('safety_distance',0.))
        self.patcher=patch('libraries.curobo.runtime_policy.export_runtime',side_effect=exported)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_straight_execution_checks_interior_grazing_sample(self):
        points = np.zeros((101, 6))
        points[:, 0] = np.linspace(-.1, .1, len(points))
        # At the interior angle zero the sphere is 2.981 mm from the box.
        for gap, expected in ((.002981, True), (.0032, False)):
            self.runtime.model.body_pos[self.runtime.model.body('obstacle').id] = [1.10 + gap, 0, 0]
            mujoco.mj_kinematics(self.runtime.model, self.runtime.data)
            baseline = self.proxy.check_path(points, resolution=.01, safety_distance=.003)
            actual = self.proxy.check_straight_execution_path(points, resolution=.01, safety_distance=.003)
            self.assertEqual(baseline.in_collision, expected)
            self.assertEqual(actual.in_collision, expected)

    def raw(self, width=None, margin=.003):
        model,data=self.runtime.model,self.runtime.data
        mujoco.mj_kinematics(model,data)
        body=int(model.geom_bodyid[0]); env=int(model.geom_bodyid[1])
        geoms=[geometry(0,body,robot=True,kind='sphere',size=(model.geom_size[0,0],0,0),center=model.geom_pos[0]),
               geometry(1,env,size=model.geom_size[1],center=data.geom_xpos[1])]
        result=snapshot(geoms, allowed=[[0,1]] if self.allow else [])
        result['policy']['safety_distance']=margin
        transform=np.asarray(result['geometries'][1]['matrix'])
        transform[:3,:3]=data.geom_xmat[1].reshape(3,3)
        result['geometries'][1]['matrix']=transform.tolist()
        result['body_world']={str(i):np.block([[data.xmat[i].reshape(3,3),data.xpos[i,:,None]],[np.zeros((1,3)),np.ones((1,1))]]).tolist() for i in range(model.nbody)}
        result.update(root=1,base_world=np.eye(4).tolist(),payload_bodies=[],tcp_body=body,tcp_local=np.eye(4).tolist(),
            tcp_world=result['body_world'][str(body)],joint_names=self.runtime.joint_names,joints=data.qpos.tolist())
        result['bodies']=[dict(id=1,parent=None)]+[dict(id=i+2,parent=i+1,matrix=np.eye(4).tolist(),pivot=np.eye(4).tolist(),
            joint_name=f'j{i}',axis=[0,0,1],kind='revolute',limit=[-np.pi,np.pi]) for i in range(6)]
        return result

    def test_path_detects_midsegment_collision(self):
        start=np.zeros(6); goal=start.copy();goal[0]=np.pi
        self.assertFalse(self.proxy.check(start).in_collision)
        self.assertFalse(self.proxy.check(goal).in_collision)
        self.assertTrue(self.proxy.check_path([start,goal],resolution=.04).in_collision)

    def test_cylinder_end_cap_proxy_is_confirmed_against_source_geometry(self):
        model = self.runtime.model
        model.geom_type[0] = mujoco.mjtGeom.mjGEOM_CYLINDER
        model.geom_size[0] = [.06, .12, 0]
        model.geom_pos[0] = [1, 0, .623]
        model.geom_size[1] = [.1, .1, .25]
        model.body_pos[-1] = [1, 0, .25]
        original = self.raw
        def raw(*args, **kwargs):
            result = original(*args, **kwargs)
            result['geometries'][0].update(kind='cylinder', size=model.geom_size[0].tolist())
            return result
        self.raw = raw
        zero = np.zeros(6)
        result = self.proxy.check(zero, safety_distance=.003)
        self.assertFalse(result.in_collision)  # Actual gap 3 mm; sphere envelope overlaps by 42 mm.
        self.assertAlmostEqual(result.minimum_distance, .003)
        self.assertTrue(self.proxy.check(zero, safety_distance=.004).in_collision)
        model.body_pos[-1, 2] += .004
        far = zero.copy(); far[0] = np.pi
        self.proxy.prepare(dict(safety_distance=.003))
        self.assertFalse(self.proxy._evaluate([far]).in_collision)
        self.assertTrue(self.proxy._evaluate([far, zero]).in_collision)
        self.allow = True
        self.checker.allowed_target_names = {'obstacle'}
        self.assertFalse(self.proxy.check(zero, safety_distance=.003).in_collision)

    def test_grasp_pose_rejects_proxy_gap_and_accepts_shallower_pose(self):
        self.checker.tool_geoms = {0}
        self.runtime.model.body_pos[-1] = [1.104, 0., 0.]
        original = self.raw
        def enlarged(*args, **kwargs):
            snapshot = original(*args, **kwargs)
            snapshot['geometries'][0]['size'][0] += .003
            return snapshot
        self.raw = enlarged
        delta = np.eye(4)
        def check(environment):
            return self.proxy.check_gripper_world(self.runtime.data, delta, environment, .003)
        hit = check({1})
        self.assertTrue(hit.in_collision)
        self.assertAlmostEqual(hit.contacts[0]['distance'], .001)
        self.assertFalse(check(set()).in_collision)
        delta[0, 3] = -.005
        self.assertFalse(check({1}).in_collision)

    def test_three_mm_boundary_and_rotated_box(self):
        self.runtime.model.body_pos[-1]=[1.103,0,0]
        self.assertFalse(self.proxy.check(np.zeros(6),safety_distance=.003-1.e-6).in_collision)
        self.runtime.model.body_pos[-1,0]-=2.e-6
        self.assertTrue(self.proxy.check(np.zeros(6),safety_distance=.003).in_collision)

    def test_rotated_environment_box(self):
        self.runtime.model.body_pos[-1]=[1.1,0,0]
        self.runtime.model.geom_size[1]=[.02,.08,.1]
        self.assertFalse(self.proxy.check(np.zeros(6)).in_collision)
        self.runtime.model.body_quat[-1]=[np.sqrt(.5),0,0,np.sqrt(.5)]
        self.assertTrue(self.proxy.check(np.zeros(6)).in_collision)

    def test_broad_phase_matches_dense_collision_classification(self):
        random=np.random.default_rng(18)
        self.proxy.prepare(dict(safety_distance=.003))
        for _ in range(30):
            configurations=random.uniform(-1,1,(4,6))
            self.proxy.broadphase=True
            actual=self.proxy._evaluate(configurations)
            self.proxy.broadphase=False
            expected=self.proxy._evaluate(configurations)
            self.assertEqual(actual.in_collision,expected.in_collision)
        self.proxy.broadphase=True

    def test_world_proxy_overlap_is_cleared_by_source_geometry(self):
        xml = self.xml.replace('type="box" size=".05 .05 .1"', 'type="sphere" size=".05"')
        model = mujoco.MjModel.from_xml_string(xml)
        self.runtime.model = model
        self.runtime.data = mujoco.MjData(model)
        model.body_pos[-1] = [1.08, .08, 0]
        original = self.raw
        def spheres(*args, **kwargs):
            result = original(*args, **kwargs)
            result['geometries'][1]['kind'] = 'sphere'
            return result
        self.raw = spheres
        result = self.proxy.check(np.zeros(6), safety_distance=.003)
        self.assertFalse(result.in_collision)
        self.assertGreater(self.proxy.stats['narrowphase_pairs'], 0)
        model.body_pos[-1] = [1.06, .06, 0]
        self.assertTrue(self.proxy.check(np.zeros(6), safety_distance=.003).in_collision)

    def test_self_proxy_overlap_is_cleared_by_source_geometry(self):
        model = self.runtime.model
        model.geom_type[0] = mujoco.mjtGeom.mjGEOM_BOX
        model.geom_size[:] = [.01, .01, .01]
        model.body_pos[-1] = [1.03, 0, 0]
        original = self.raw
        def boxes(*args, **kwargs):
            result = original(*args, **kwargs)
            result['geometries'][0]['kind'] = 'box'
            result['geometries'][0]['size'] = [.01, .01, .01]
            result['geometries'][1]['robot'] = True
            result['geometries'][1]['matrix'] = np.eye(4).tolist()
            return result
        self.raw = boxes
        self.assertFalse(self.proxy.check(np.zeros(6), safety_distance=.003).in_collision)
        self.assertGreater(self.proxy.stats['narrowphase_pairs'], 0)
        model.body_pos[-1] = [1.015, 0, 0]
        result = self.proxy.check(np.zeros(6), safety_distance=.003)
        self.assertTrue(result.in_collision)
        self.assertTrue(result.contacts[0]['self_collision'])

    def test_path_cache_is_invalidated_by_world_and_policy(self):
        points=np.zeros((3,6))
        self.assertFalse(self.proxy.check_path(points).in_collision)
        self.assertFalse(self.proxy.check_path(points).in_collision)
        self.assertEqual(self.proxy.stats['path_hits'],1)
        self.runtime.model.body_pos[-1]=[1,0,0]
        self.assertTrue(self.proxy.check_path(points).in_collision)
        self.allow=True
        self.checker.allowed_target_names={'obstacle'}
        self.assertFalse(self.proxy.check_path(points).in_collision)

    def test_validation_rejects_bad_input(self):
        for points in ([],[[np.nan]*6],[[0]*5]):
            with self.assertRaises(ValueError):
                self.proxy.check_path(points)
        from planning.common.errors import PlanningError
        with self.assertRaises(PlanningError) as raised:
            self.proxy.check_path([[10]*6])
        self.assertEqual(raised.exception.code, 'JOINT_LIMIT_VIOLATION')
        self.assertEqual(raised.exception.details['joints'][0]['joint'], 'j0')
        with self.assertRaises(ValueError):
            self.proxy.check_path([[0]*6],resolution=0)

    def test_curobo_export_uses_exact_sphere_coordinates(self):
        frozen=self.proxy.export_runtime(dict(safety_distance=.003))
        with tempfile.TemporaryDirectory() as directory:
            converted=convert_runtime({'_runtime_collision':frozen},directory)
            robot=next(g for g in frozen['geometries'] if g['robot'])
            self.assertEqual(converted['primitive_spheres'][f'runtime_geom_{robot["id"]}'],robot['spheres'])
            self.assertEqual(converted['planning_proxy'],frozen['planning_proxy'])

    def test_scene_drift_during_validation_is_rejected(self):
        original=self.proxy._evaluate
        def drift(*args,**kwargs):
            result=original(*args,**kwargs)
            self.runtime.model.body_pos[-1,0]+=.1
            return result
        self.proxy._evaluate=drift
        with self.assertRaisesRegex(RuntimeError,'changed during'):
            self.proxy.check_path(np.zeros((2,6)))

    def test_lift_bounds_are_measured_on_proxy_and_do_not_follow_motion(self):
        self.runtime.model.body_pos[-1]=[1.08,0,0]
        self.checker._lift_clearance_pairs={frozenset((0,1)):.001}
        self.proxy.capture_lift_clearance(.003, {0})
        self.assertTrue(self.proxy.lift_bounds)
        self.assertFalse(self.proxy.check(np.zeros(6),safety_distance=.003).in_collision)
        self.runtime.model.body_pos[-1,0]-=.001
        self.assertTrue(self.proxy.check(np.zeros(6),safety_distance=.003).in_collision)
        self.runtime.model.body_pos[-1,0]+=.01
        self.assertFalse(self.proxy.check(np.zeros(6),safety_distance=.003).in_collision)

    def test_proxy_only_lift_gap_obeys_ordered_path_and_restores_margin(self):
        from collision.lift_clearance import validate_lift_path
        from demo.collision.grasp_collision import GraspCollisionChecker
        from planning.common.errors import CollisionPlanningError

        # The source sphere is 5 mm clear but the planning envelope extends
        # another 3 mm. Rotate the offset tool toward or away from the box.
        self.runtime.model.body_pos[-1] = [1., -.105, 0.]
        original = self.raw
        def enlarged(*args, **kwargs):
            result = original(*args, **kwargs)
            result['geometries'][0]['size'][0] += .003
            return result
        self.raw = enlarged
        self.checker._lift_clearance_pairs = {}
        self.checker.support_geoms = set()
        self.checker.geom_names = ['tool', 'box']
        self.checker._position_probe = lambda data, q: GraspCollisionChecker._position_probe(
            self.checker, data, q)
        request = {'constraints': {'safety_distance': .003}}
        def check(*angles):
            points = np.zeros((len(angles), 6))
            points[:, 0] = angles
            validate_lift_path(self.checker, {'waypoints': points}, request)

        for start_y in [-.105, -.101]:  # positive gap, then penetrating proxy
            with self.subTest(start_y=start_y):
                self.runtime.model.body_pos[-1, 1] = start_y
                self.proxy.capture_lift_clearance(.003, set())
                self.assertFalse(self.proxy.lift_bounds)
                self.proxy.capture_lift_clearance(.003, {0})
                self.assertEqual(len(self.proxy.lift_bounds), 1)
                policy = self.proxy.export_runtime(request['constraints'])['policy']
                self.assertAlmostEqual(policy['distance_overrides'][0][2], abs(start_y) - .103001)
                if start_y == -.101:
                    self.checker._lift_clearance_pairs = {frozenset((0, 1)): .001}
                check(0., .0004, .007, .0065)
                for path in [(0., -.0001), (0., .0004, .0002), (0., .007, .0008)]:
                    with self.assertRaises(CollisionPlanningError):
                        check(*path)
        self.proxy.lift_bounds.clear()
        self.checker._lift_clearance_pairs.clear()
        self.assertFalse(self.proxy.export_runtime(request['constraints'])['policy']['distance_overrides'])

    def test_source_lift_progress_rejects_renewed_penetration(self):
        from demo.collision.grasp_collision import GraspCollisionChecker
        from planning.common.errors import CollisionPlanningError

        self.runtime.model.body_pos[-1] = [1., -.098, 0.]
        self.checker.planning_proxy = None
        self.checker.support_geoms = set()
        self.checker.geom_names = ['tool', 'box']
        self.checker._position_probe = lambda data, q: GraspCollisionChecker._position_probe(
            self.checker, data, q)
        self.checker._lift_clearance_pairs = {frozenset((0, 1)): -.002}
        request = {'constraints': {'safety_distance': .003}}
        points = np.zeros((4, 6))
        points[:, 0] = [0., .001, .0025, .006]
        GraspCollisionChecker.validate_lift_path(self.checker, {'waypoints': points}, request)
        points[-1, 0] = .0015
        with self.assertRaisesRegex(CollisionPlanningError, 'source'):
            GraspCollisionChecker.validate_lift_path(self.checker, {'waypoints': points}, request)

    def test_contact_allowance_reuses_shapes_but_refreshes_policy(self):
        self.proxy.check(np.zeros(6), safety_distance=.003)
        before = deepcopy(self.proxy.snapshot)
        for allow in (True, False):
            self.allow = allow
            self.checker.allow_gripper_environment_contact = allow
            with patch('collision.proxy._cover_box', side_effect=AssertionError('geometry rebuilt')):
                self.proxy.prepare(dict(safety_distance=.003))
            fresh = simplify_snapshot(self.raw(margin=.003))
            self.assertEqual(self.proxy.snapshot['policy']['allowed_pairs'], fresh['policy']['allowed_pairs'])
            self.assertEqual(self.proxy.snapshot['policy']['distance_overrides'], fresh['policy']['distance_overrides'])
            self.assertEqual(self.proxy.snapshot['geometries'], fresh['geometries'])
        self.assertEqual(self.proxy.snapshot['geometries'], before['geometries'])

    def test_preview_reuses_fits_with_current_policy_and_transforms(self):
        self.proxy.check(np.zeros(6), safety_distance=.003)
        original = deepcopy(self.proxy.snapshot)
        preview = self.proxy.for_preview(self.checker)
        self.runtime.model.body_pos[-1, 1] += .1
        self.allow = True
        self.checker.allow_gripper_environment_contact = True
        with patch('collision.proxy.simplify_snapshot', side_effect=AssertionError('shapes rebuilt')):
            actual = preview.prepare(dict(safety_distance=.003))
        fresh = simplify_snapshot(self.raw(margin=.003))
        self.assertEqual(actual['geometries'], fresh['geometries'])
        self.assertEqual(actual['policy']['allowed_pairs'], fresh['policy']['allowed_pairs'])
        self.assertEqual(self.proxy.snapshot, original)
        self.runtime.model.geom_size[1, 0] += .02
        changed = preview.prepare(dict(safety_distance=.003))
        self.assertEqual(changed['geometries'], simplify_snapshot(self.raw(margin=.003))['geometries'])

    def test_policy_split_refits_affected_group_and_relaxation_keeps_the_fit(self):
        geoms = [geometry(0, 1, robot=True), geometry(1, 1, robot=True, center=(.1, 0, 0)), geometry(2, 2)]
        merged = snapshot(geoms, allowed=[[0, 1]])
        split = snapshot(geoms, allowed=[[0, 1], [0, 2]], overrides=[[1, 2, .007]])
        split['policy']['arm_environment_pairs'] = [[1, 2]]
        with patch('libraries.curobo.runtime_policy.export_runtime', side_effect=[merged, split, merged]):
            self.proxy.prepare(dict(safety_distance=.003))
            self.runtime.contact_target = 'obstacle'
            with patch('collision.proxy.fit_environment_boxes', side_effect=AssertionError('unchanged box refitted')):
                actual = self.proxy.prepare(dict(safety_distance=.003))
            oracle = simplify_snapshot(split)
            self.assertEqual(actual['geometries'], oracle['geometries'])
            for field in ('allowed_pairs', 'distance_overrides', 'arm_environment_pairs'):
                self.assertEqual(actual['policy'][field], oracle['policy'][field])
            self.runtime.contact_target = 'new_target'
            with patch('collision.proxy.simplify_snapshot', side_effect=AssertionError('compatible layout rebuilt')):
                restored = self.proxy.prepare(dict(safety_distance=.003))
            self.assertEqual(restored['geometries'], actual['geometries'])
            self.assertEqual(restored['policy']['allowed_pairs'], [[0, 1]])

    def test_contact_target_change_keeps_local_geometry_and_updates_world_pose(self):
        self.proxy.check(np.zeros(6), safety_distance=.003)
        self.allow = True
        self.checker.allowed_target_names = {'obstacle'}
        self.runtime.contact_target = 'obstacle'
        self.runtime.model.body_pos[-1, 1] += .1
        with patch('collision.proxy._cover_box', side_effect=AssertionError('geometry rebuilt')):
            snapshot = self.proxy.prepare(dict(safety_distance=.003))
        fresh = simplify_snapshot(self.raw(margin=.003))
        self.assertEqual(snapshot['geometries'], fresh['geometries'])
        self.assertEqual(snapshot['policy']['allowed_pairs'], fresh['policy']['allowed_pairs'])

    def test_lift_threshold_updates_reuse_geometry_and_match_fresh_build(self):
        self.runtime.model.body_pos[-1] = [1.08, 0, 0]
        self.checker._lift_clearance_pairs = {frozenset((0, 1)): .001}
        self.proxy.capture_lift_clearance(.003, {0})
        builds = self.proxy.stats['builds']
        spheres = self.proxy.spheres
        result = self.proxy.check(np.zeros(6), safety_distance=.003)
        self.assertFalse(result.in_collision)
        self.assertEqual(self.proxy.stats['builds'], builds)
        self.assertIs(self.proxy.spheres, spheres)
        first = self.proxy.export_runtime(dict(safety_distance=.003))
        self.proxy._key = None
        self.proxy._structure_key = None
        self.proxy._compiled.clear()
        fresh = self.proxy.export_runtime(dict(safety_distance=.003))
        self.assertEqual(first['geometries'], fresh['geometries'])
        self.assertEqual(first['policy']['allowed_pairs'], fresh['policy']['allowed_pairs'])
        self.assertEqual(first['policy']['distance_overrides'], fresh['policy']['distance_overrides'])
        oracle = simplify_snapshot(self.raw(margin=.003), lift_bounds=self.proxy.lift_bounds)
        self.assertEqual(fresh['policy']['distance_overrides'], oracle['policy']['distance_overrides'])
        self.assertEqual(fresh['geometries'], oracle['geometries'])
        relaxed_fingerprint = fresh['policy']['fingerprint']
        builds = self.proxy.stats['builds']
        self.proxy.lift_bounds.clear()
        restored = self.proxy.check(np.zeros(6), safety_distance=.003)
        self.assertTrue(restored.in_collision)
        self.assertEqual(self.proxy.stats['builds'], builds)
        self.assertNotEqual(self.proxy.snapshot['policy']['fingerprint'], relaxed_fingerprint)

    def test_broad_phase_matches_dense_with_multiple_robot_groups(self):
        # Every exported source must refer to a real MuJoCo geom now that
        # candidate proxy overlaps are confirmed against source geometry.
        xml = self.xml.replace('</worldbody>',
            '<body name="extra"><geom type="sphere" size=".12" pos=".9 0 0"/></body></worldbody>')
        model = mujoco.MjModel.from_xml_string(xml)
        self.runtime.model = model
        self.runtime.data = mujoco.MjData(model)
        original=self.raw
        def multiple(*args,**kwargs):
            result=original(*args,**kwargs)
            body = int(model.geom_bodyid[2])
            result['geometries'].append(geometry(2,body,robot=True,kind='sphere',size=(.12,0,0),center=(.9,0,0)))
            result['body_world'][str(body)] = np.eye(4).tolist()
            return result
        self.raw=multiple
        self.test_broad_phase_matches_dense_collision_classification()

    def test_query_scope_guards_once_before_and_after_multiple_checks(self):
        from collision.planning_policy import planning_signature
        self.proxy.prepare(dict(safety_distance=.003))
        with patch('collision.planning_policy.planning_signature',wraps=planning_signature) as guard:
            with self.proxy.query_scope():
                self.proxy.check(np.zeros(6),safety_distance=.003)
                self.proxy.check_path(np.zeros((3,6)),safety_distance=.003)
            self.assertEqual(guard.call_count,2)

    def test_query_scope_rejects_drift_after_last_check(self):
        with self.assertRaisesRegex(RuntimeError,'changed during'):
            with self.proxy.query_scope():
                self.proxy.check(np.zeros(6))
                self.runtime.model.body_pos[-1,0]+=.1

    def rrt_inputs(self):
        from planning import CollisionFreePlanner
        self.checker.check=self.proxy.check
        self.checker.check_path=self.proxy.check_path
        planner=CollisionFreePlanner(
            {'planning':{'collision_free':{'optimize_path':False,'shortcut_time':0.}}},
            collision_checker=self.checker,joint_limits=self.runtime.joint_limits)
        path={'path_type':'joint','start':np.zeros(6),'goal':np.full(6,.02)}
        request={'motion':{'path_constraint':'soft'},
                 'planning':{'planning_time':2.,'max_attempts':1},
                 'constraints':{'safety_distance':.003,'velocity_scale':.4}}
        return planner,path,request

    def test_rrt_guards_once_and_matches_unscoped_collision_queries(self):
        from collision.planning_policy import planning_signature
        planner,path,request=self.rrt_inputs()
        self.proxy.prepare(request['constraints'])
        original=self.proxy._evaluate
        queries=[]
        def record(*args,**kwargs):
            result=original(*args,**kwargs)
            queries.append((np.asarray(args[0]).copy(),result.in_collision))
            return result
        with patch.object(self.proxy,'_evaluate',side_effect=record):
            with patch('collision.planning_policy.planning_signature',wraps=planning_signature) as guard:
                trajectory=planner.plan(path,request,{})
                self.assertEqual(guard.call_count,2)
        self.assertGreater(len(queries),3)
        for points,hit in queries:
            self.assertEqual(original(points).in_collision,hit)
        self.assertIsNone(self.proxy._scope_state)
        stages=trajectory['diagnostics']['planning_stages_s']
        self.assertGreaterEqual(stages['proxy_state_guards'],0.)
        self.assertEqual(trajectory['diagnostics']['planning_proxy_cache']['builds'],0)

    def test_rrt_rejects_scene_drift_during_search_and_clears_scope(self):
        planner,path,request=self.rrt_inputs()
        original=planner._rrt_connect
        def drift(*args,**kwargs):
            result=original(*args,**kwargs)
            self.runtime.model.body_pos[-1,0]+=.1
            return result
        with patch.object(planner,'_rrt_connect',side_effect=drift):
            with self.assertRaisesRegex(RuntimeError,'changed during'):
                planner.plan(path,request,{})
        self.assertIsNone(self.proxy._scope_state)
        self.assertFalse(self.proxy._paths)

    def test_rrt_rejects_policy_drift_and_clears_scope_on_failure(self):
        planner,path,request=self.rrt_inputs()
        def drift(*args,**kwargs):
            self.checker.scene_revision=1
            raise ValueError('failed search')
        with patch.object(planner,'_rrt_connect',side_effect=drift):
            with self.assertRaisesRegex(RuntimeError,'changed during'):
                planner.plan(path,request,{})
        self.assertIsNone(self.proxy._scope_state)

    def test_arm_motion_refreshes_state_without_rebuilding_geometry(self):
        self.proxy.check(np.zeros(6), safety_distance=.003)
        pairs=self.proxy.world_pairs
        self.runtime.data.qpos[0]=.4
        actual=self.proxy.check(self.runtime.data.qpos, safety_distance=.003)
        self.assertEqual(self.proxy.stats['builds'],1)
        self.assertEqual(self.proxy.stats['state_refreshes'],1)
        self.assertIs(self.proxy.world_pairs,pairs)
        refreshed=deepcopy(self.proxy.snapshot)
        self.proxy._structure_key=None
        self.proxy._key=None
        self.proxy._compiled.clear()
        expected=self.proxy.check(self.runtime.data.qpos, safety_distance=.003)
        self.assertEqual(actual.in_collision,expected.in_collision)
        np.testing.assert_allclose(refreshed['tcp_world'],self.proxy.snapshot['tcp_world'])
        for old,new in zip(refreshed['bodies'],self.proxy.snapshot['bodies']):
            if 'matrix' in old:
                np.testing.assert_allclose(old['matrix'],new['matrix'],atol=1.e-12)

    def test_policy_or_shape_change_rebuilds_after_state_refresh(self):
        self.proxy.check(np.zeros(6), safety_distance=.003)
        self.runtime.data.qpos[0]=.2
        self.proxy.check(np.zeros(6), safety_distance=.003)
        self.runtime.model.geom_size[0,0]=.2
        self.proxy.check(np.zeros(6), safety_distance=.003)
        self.assertEqual(self.proxy.stats['builds'],2)
        self.allow=True
        self.checker.allowed_target_names={'obstacle'}
        self.proxy.check(np.zeros(6), safety_distance=.003)
        self.assertEqual(self.proxy.stats['builds'],3)

    def test_scene_sync_refreshes_metadata_and_invalidates_path_results(self):
        self.proxy.check_path(np.zeros((2,6)), safety_distance=.003)
        self.checker.scene_revision=9
        self.proxy.check_path(np.zeros((2,6)), safety_distance=.003)
        self.assertEqual(self.proxy.stats['builds'],1)
        self.assertEqual(self.proxy.stats['state_refreshes'],1)
        self.assertEqual(self.proxy.stats['path_hits'],0)
        self.assertEqual(self.proxy.snapshot['policy']['scene_revision'],9)

    def test_returning_policy_reuses_only_compilation_not_path_results(self):
        points=np.zeros((2,6))
        self.proxy.check_path(points, safety_distance=.003)
        self.allow=True
        self.checker.allowed_target_names={'obstacle'}
        self.proxy.check_path(points, safety_distance=.003)
        self.allow=False
        self.checker.allowed_target_names=None
        self.runtime.data.qpos[0]=np.pi/2
        result=self.proxy.check(np.r_[np.pi/2,np.zeros(5)], safety_distance=.003)
        self.assertTrue(result.in_collision)
        self.assertEqual(self.proxy.stats['builds'],2)
        self.assertEqual(self.proxy.stats['structure_hits'],1)
        self.assertEqual(self.proxy.stats['path_hits'],0)

    def test_compiled_policy_cache_is_bounded(self):
        for revision in range(7):
            self.proxy.prepare(dict(safety_distance=revision * .001))
        self.assertEqual(len(self.proxy._compiled),4)

    def test_free_object_pose_refreshes_world_and_rejects_new_collision(self):
        model=mujoco.MjModel.from_xml_string(self.xml.replace(
            '<body name="obstacle" pos="0 1 0">',
            '<body name="obstacle" pos="0 1 0"><freejoint/>'))
        data=mujoco.MjData(model)
        self.runtime.model=model
        self.runtime.data=data
        self.runtime.get_joint_positions=lambda:data.qpos[:6].copy()
        self.assertFalse(self.proxy.check_path(np.zeros((2,6))).in_collision)
        data.qpos[6:9]=[1,0,0]
        data.qpos[9:13]=[np.sqrt(.5),0,0,np.sqrt(.5)]
        self.assertTrue(self.proxy.check_path(np.zeros((2,6))).in_collision)
        self.assertEqual(self.proxy.stats['builds'],1)
        self.assertEqual(self.proxy.stats['state_refreshes'],1)
        self.assertEqual(self.proxy.stats['path_hits'],0)
        np.testing.assert_allclose(self.proxy.world_centers,[[1,0,0]],atol=1.e-12)

    def test_mocap_pose_refreshes_world_without_reusing_path_result(self):
        model=mujoco.MjModel.from_xml_string(self.xml.replace(
            '<body name="obstacle" pos="0 1 0">',
            '<body name="obstacle" mocap="true" pos="0 1 0">'))
        data=mujoco.MjData(model)
        self.runtime.model=model
        self.runtime.data=data
        self.runtime.get_joint_positions=lambda:data.qpos.copy()
        self.assertFalse(self.proxy.check_path(np.zeros((2,6))).in_collision)
        data.mocap_pos[0]=[1,0,0]
        self.assertTrue(self.proxy.check_path(np.zeros((2,6))).in_collision)
        self.assertEqual(self.proxy.stats['builds'],1)
        self.assertEqual(self.proxy.stats['state_refreshes'],1)
        self.assertEqual(self.proxy.stats['path_hits'],0)

    def test_direct_diagnostics_report_build_and_state_refresh(self):
        from planning.planners.direct_planner import DirectPlanner
        self.checker.check=self.proxy.check
        self.checker.check_path=self.proxy.check_path
        planner=DirectPlanner(collision_checker=self.checker,joint_limits=self.runtime.joint_limits)
        path={'path_type':'joint','joint_waypoints':np.zeros((2,6))}
        request={'constraints':{'avoid_collision':True,'safety_distance':.003,'velocity_scale':.4}}
        first=planner.plan(path,request,{})
        self.assertEqual(first['diagnostics']['planning_proxy_cache']['builds'],1)
        self.runtime.data.qpos[0]=.2
        second=planner.plan(path,request,{})
        self.assertEqual(second['diagnostics']['planning_proxy_cache']['builds'],0)
        self.assertEqual(second['diagnostics']['planning_proxy_cache']['state_refreshes'],1)


if __name__=='__main__':
    unittest.main()
