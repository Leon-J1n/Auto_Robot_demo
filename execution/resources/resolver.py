"""Canonical scene resolution and execution-to-planning state synchronization."""
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
from copy import deepcopy
from contextlib import contextmanager
import xml.etree.ElementTree as ET

from execution.resources.joints import joint_names

import numpy as np
from scipy.spatial.transform import Rotation

from collision.assets.fixed_urdf import physics_object


def component(obj, name):
    return next((c['properties'] for c in obj.get('components', [])
                 if c['component_type'] == name), {})


DEFAULT_SCENE_SETTINGS = {
    'planning_collision_proxy': {
        'enabled': True,
        'sphere_cell_size': 0.035,
        'container_names': ['Tray', 'Basket'],
        'batch_size': 32,
    },
    'named_targets': {},
    'move_defaults': {
        'constraints': {
            'avoid_collision': True,
            'safety_distance': 0.003,
            'timeout': 60.0,
        },
        'planning': {
            'mode': 'auto',
            'planning_time': 30.0,
            'allow_replan': True,
            'collision_validation': {'spline_subdivisions': 2},
        },
    },
    'object_library': {
        'base_url': 'http://127.0.0.1:8000',
        'uid': 0,
        'pose_convention': 'object-local grasp center; metres; fixed-axis XYZ Euler radians',
    },
}


def apply_default_scene_settings(scene, global_config=None):
    """Add portable defaults so complete scenes do not need a runtime file."""
    result = deepcopy(scene)
    from ..config import load_global_config
    config = global_config if global_config is not None else load_global_config()
    defaults = deepcopy(DEFAULT_SCENE_SETTINGS)
    defaults['move_defaults']['constraints'].update(config['motion'])
    defaults['trajectory'] = deepcopy(config['trajectory'])
    if 'linear_sampling' in config['planning']:
        defaults['move_defaults']['planning']['linear_sampling'] = deepcopy(config['planning']['linear_sampling'])
    for key, value in defaults.items():
        current = result.get(key)
        if not isinstance(current, dict):
            result[key] = deepcopy(value)
            continue
        for nested_key, nested_value in value.items():
            if nested_key not in current:
                current[nested_key] = deepcopy(nested_value)
            elif isinstance(nested_value, dict) and isinstance(current[nested_key], dict):
                for leaf_key, leaf_value in nested_value.items():
                    current[nested_key].setdefault(leaf_key, deepcopy(leaf_value))
    result['move_defaults']['planning'].setdefault('collision_validation', {}).setdefault(
        'resolution_rad', config['planning']['collision_validation']['resolution_rad'])
    return result


def apply_runtime_config(scene, config):
    """Build an execution view without writing extensions into the asset scene."""
    if any(config.get(k) != scene.get(k) for k in ('scene_id', 'scene_version')):
        raise ValueError('Runtime configuration scene identity mismatch')
    result = deepcopy(scene)
    settings = config.get('scene_settings', {})
    if set(settings) - {'named_targets', 'move_defaults', 'object_library', 'trajectory', 'planning_collision_proxy'}:
        raise ValueError('Unsupported runtime scene settings')
    result.update(deepcopy(settings))
    objects = {str(o['object_id_in_scene']): o for o in result['objects']}
    allowed = {'RobotModelRef', 'GripperModel', 'AssetRef', 'Collider', 'RigidBody', 'MeshRenderer', 'RobotAttachment', 'ArticulatedModel'}
    for ident, components in config.get('object_components', {}).items():
        if ident not in objects:
            raise ValueError(f'Runtime configuration references unknown object: {ident}')
        seen = set()
        for entry in components:
            kind = entry['component_type']
            if kind not in allowed or kind in seen:
                raise ValueError(f'Unsupported or duplicate runtime component: {kind}')
            seen.add(kind)
            target = objects[ident]['components']
            existing = next((c for c in target if c['component_type'] == kind), None)
            if existing is None:
                target.append(deepcopy(entry))
            else:
                existing['properties'].update(deepcopy(entry['properties']))
    excluded = set(map(str, config.get('nonphysical_objects', [])))
    for ident in excluded:
        if ident not in objects or not (component(objects[ident], 'Camera') or component(objects[ident], 'Light')):
            raise ValueError('Only camera/light objects may be excluded from the control scene')
    result['objects'] = [o for o in result['objects'] if str(o['object_id_in_scene']) not in excluded]
    for obj in result['objects']:
        transform = component(obj, 'Transform')
        q = np.asarray(transform.get('quaternion_xyzw', [0, 0, 0, 1]), dtype=float)
        norm = np.linalg.norm(q)
        if q.shape == (4,) and np.isfinite(norm) and abs(norm-1) < 1e-4:
            transform['quaternion_xyzw'] = (q/norm).tolist()
    return result


def pose_matrix(obj):
    p = component(obj, 'Transform')
    q = np.asarray(p.get('quaternion_xyzw', [0, 0, 0, 1]), dtype=float)
    xyz = np.asarray(p.get('position', [0, 0, 0]), dtype=float)
    if q.shape != (4,) or xyz.shape != (3,) or not np.all(np.isfinite(np.r_[q, xyz])):
        raise ValueError('Transform requires finite position and unit xyzw quaternion')
    norm = np.linalg.norm(q)
    if not np.isclose(norm, 1.0, atol=1e-3):
        raise ValueError('Transform requires finite position and unit xyzw quaternion')
    if norm != 1.0:
        q = q / norm
    scale = np.asarray(p.get('scale', [1, 1, 1]), dtype=float)
    if scale.shape != (3,) or not np.all(np.isfinite(scale)) or np.any(scale <= 0):
        raise ValueError('Transform scale requires three finite positive values')
    if p.get('parent') is not None:
        raise ValueError('This scene compiler requires world-parented objects')
    if not np.allclose(scale, [1, 1, 1]):
        asset = component(obj, 'AssetRef').get('asset_path', '')
        shape = component(obj, 'Collider').get('shape')
        supported = shape in {'box', 'cylinder'} or Path(asset).suffix.lower() in {'.obj', '.stl'}
        uniform_mechanism = (component(obj, 'ArticulatedModel') and Path(asset).suffix.lower() == '.urdf'
                             and np.allclose(scale, scale[0]))
        if component(obj, 'ArticulatedModel') or Path(asset).suffix.lower() == '.urdf':
            supported = uniform_mechanism
        if component(obj, 'RobotModelRef') or not supported:
            raise ValueError('Scaled articulated or unsupported geometry is not supported')
        if shape == 'cylinder' and not np.isclose(scale[0], scale[1]):
            raise ValueError('Non-uniform cylinder scale is unsupported')
    t = np.eye(4)
    t[:3, :3], t[:3, 3] = Rotation.from_quat(q).as_matrix(), xyz
    return t


@dataclass(frozen=True)
class ResolvedResources:
    scene_file: Path
    scene: dict
    robot_object: dict
    robot_urdf: Path
    asset_root: Path
    joint_names: tuple
    initial_joints: np.ndarray
    backend_name: str
    backend_resource: dict
    fingerprint: str
    robot_xml: object = None

    def asset(self, value):
        path = (self.asset_root / value).resolve()
        if not path.is_file():
            raise FileNotFoundError(f'Missing scene asset: {path}')
        return path


class SceneResourceCoordinator:
    def __init__(self, catalog=None, *, scene_file=None, asset_root=None):
        self.scene_file = Path(scene_file).expanduser().resolve() if scene_file else None
        self.catalog_path = Path(catalog).resolve() if catalog else None
        self.asset_root = Path(asset_root).expanduser().resolve() if asset_root else None
        self.catalog = (json.loads(self.catalog_path.read_text(encoding='utf-8'))
                        if self.catalog_path else {})

    def resolve(self, task, backend='mujoco'):
        if task.get('schema_version') != '2.0' or not task.get('request_id'):
            raise ValueError('Task requires schema_version=2.0 and request_id')
        if self.scene_file:
            path = self.scene_file
            scene_probe = json.loads(path.read_text(encoding='utf-8'))
            record = {
                'version': scene_probe.get('scene_version'),
                'path': path.name,
                'backend_resources': {'mujoco': {'format': 'generate_from_scene', 'options': {}}},
            }
            self.catalog = {'asset_root': str(self.asset_root or path.parent), 'scenes': {}}
        else:
            from ..tools.catalog_migration import register_scene
            self.catalog = register_scene(
                self.catalog_path,
                self.catalog_path.parent / 'scenes',
                task.get('scene_id'),
                task.get('scene_version'),
            )
            record = self.catalog['scenes'].get(str(task.get('scene_id'))) or self.catalog['scenes'].get(task.get('scene_id'))
            if record is None or record['version'] != task.get('scene_version'):
                raise ValueError('Unknown scene_id or scene_version mismatch')
            path = (self.catalog_path.parent / record['path']).resolve()
        if record['version'] != task.get('scene_version'):
            raise ValueError('Scene version mismatch')
        scene = json.loads(path.read_text(encoding='utf-8'))
        if scene.get('scene_schema_version') not in (1, 2):
            raise ValueError('Supported scene_schema_version values are 1 and 2')
        if scene['scene_id'] != task['scene_id'] or scene['scene_version'] != task['scene_version']:
            raise ValueError('Scene identity disagrees with catalog/task')
        from ..config import load_global_config, validate_config, trajectory_settings
        global_config = load_global_config()
        scene = apply_default_scene_settings(scene, global_config)
        runtime_bytes = b''
        if record.get('runtime_config'):
            runtime_base = self.catalog_path.parent if self.catalog_path else path.parent
            runtime_path = (runtime_base / record['runtime_config']).resolve()
            runtime_bytes = runtime_path.read_bytes()
            scene = apply_runtime_config(scene, json.loads(runtime_bytes))
        scene = apply_default_scene_settings(scene, global_config)
        task_defaults = validate_config(task.get('defaults', {}), partial=True)
        scene['move_defaults']['constraints'].update(task_defaults.get('motion', {}))
        scene['trajectory'].update(task_defaults.get('trajectory', {}))
        validate_config({'motion': {key: scene['move_defaults']['constraints'][key]
                                   for key in global_config['motion']}}, partial=True)
        scene['trajectory'] = trajectory_settings(scene)
        # Assemble new OLS MetadataRef authoring scenes into executable components.
        if not any(component(o, 'RobotModelRef').get('urdf') for o in scene.get('objects', [])):
            if any(component(o, 'MetadataRef').get('type') == 'robot' for o in scene.get('objects', [])):
                from demo.scene.assembler import SceneAssembler
                from services.object_library import ObjectLibraryClient, LocalObjectLibraryService
                config = scene.get('object_library', {})
                client = ObjectLibraryClient(config.get('base_url', 'http://127.0.0.1:8000'), uid=config.get('uid', 0))
                service = None
                robot_id = next(int(component(o, 'MetadataRef').get('path', '').rsplit('/', 1)[-1]) for o in scene['objects'] if component(o, 'MetadataRef').get('type') == 'robot')
                try:
                    client.get_robot(robot_id)
                except Exception:
                    service = LocalObjectLibraryService()
                    client = ObjectLibraryClient(service.url, uid=config.get('uid', 0))
                try:
                    root = self.asset_root or (self.catalog_path.parent / self.catalog['asset_root']).resolve()
                    scene = SceneAssembler(root, client).assemble(scene, task=task)
                finally:
                    if service is not None:
                        service.close()
        robots = [o for o in scene['objects'] if component(o, 'RobotModelRef')]
        if len(robots) != 1:
            raise ValueError('Exactly one robot is supported by this runner')
        config = scene.get('scene_config')
        if config is not None:
            arms = config.get('arms')
            if config.get('arm_count') != 1 or not isinstance(arms, list) or len(arms) != 1:
                raise ValueError('Only scenes with a single configured arm are supported')
            binding = arms[0]
            if (binding.get('arm_name') != 'arm1' or binding.get('arm_in_robot') != 'arm1'
                    or binding.get('object_id_in_scene') != robots[0]['object_id_in_scene']):
                raise ValueError('Invalid arm1 binding to the scene robot instance')
        for command in task.get('commands', []):
            arm = command.get('arm', 'single')
            if arm != 'arm1' and (config is not None or arm != 'single'):
                raise ValueError(f"Command {command.get('command_id')} requires arm=arm1")
            command['arm'] = 'arm1'
        for obj in scene['objects']:
            driver = component(obj, 'RobotDriver')
            if 'joint_sequence' in driver:
                driver['joint_sequence'] = joint_names(driver)
        ref = component(robots[0], 'RobotModelRef')
        if not ref.get('urdf'):
            raise ValueError('Scene RobotModelRef must define urdf')
        root = self.asset_root or (self.catalog_path.parent / self.catalog['asset_root']).resolve()
        urdf = (root / ref['urdf']).resolve()
        if not urdf.is_file():
            raise FileNotFoundError(f'Missing robot URDF: {urdf}')
        from collision.assets.robot_visual import prepare_robot_visual_collisions
        source_urdf = urdf
        urdf = prepare_robot_visual_collisions(urdf, ref.get('collision_geometry'))
        ref['source_urdf'] = str(source_urdf)
        ref['urdf'] = str(urdf)
        tree = ET.parse(urdf).getroot()
        attachments = [o for o in scene['objects'] if component(o, 'RobotAttachment')]
        if len({o['object_id_in_scene'] for o in scene['objects']}) != len(scene['objects']) or len({o['object_name_in_scene'] for o in scene['objects']}) != len(scene['objects']):
            raise ValueError('Duplicate scene object ID/name')
        for obj in attachments:
            mount = component(obj, 'RobotAttachment')
            source = component(obj, 'GripperModel')
            metadata = component(obj, 'MetadataRef')
            model_path = metadata.get('path', '')
            if metadata.get('type') == 'robot' and isinstance(model_path, str) and model_path.startswith('$LIBRARY_SERVER/'):
                try:
                    source = deepcopy(source)
                    source['_ols_model_id'] = int(model_path.rsplit('/', 1)[1])
                    source['_ols_asset_type'] = 'robot'
                except ValueError:
                    raise ValueError('Gripper MetadataRef path must contain an integer OLS model ID')
            if mount.get('parent_object_id') != robots[0]['object_id_in_scene'] or mount.get('connection_type') != 'fixed':
                raise ValueError('Only fixed attachments to the scene robot are supported')
            if component(obj, 'Transform').get('parent') != mount['parent_object_id']:
                raise ValueError('Attachment Transform.parent disagrees with RobotAttachment')
            if component(robots[0], 'GripperModel'):
                raise ValueError('Only one gripper attachment is supported')
            source = deepcopy(source)
            tool_source = (root / source['urdf']).resolve()
            source['source_urdf'] = str(tool_source)
            tool_options = deepcopy(source.get('collision_geometry') or {})
            # Preserve the Robotiq linkage cavities around the grasp volume.
            # An eight-part envelope bridges them and can block the arm before
            # the fingers close. Keep this in the shared generation/cache path.
            tool_links = {link.get('name') for link in ET.parse(tool_source).findall('link')}
            for side in ('left', 'right'):
                link = f'robotiq_2f85_{side}_spring_link'
                if link in tool_links:
                    override = tool_options.setdefault('link_overrides', {}).setdefault(link, {})
                    override.setdefault('max_convex_hulls', 32)
                    override.setdefault('threshold', .01)
            source['urdf'] = str(prepare_robot_visual_collisions(
                tool_source, tool_options))
            component(obj, 'GripperModel').update(source)
            robots[0]['components'].append({'component_type': 'GripperModel', 'properties': deepcopy(source)})
        from .assembly import assemble_robot
        assembled = assemble_robot(urdf, root, attachments)
        scene['objects'] = [o for o in scene['objects'] if o not in attachments]
        roots = {link.get('name') for link in tree.findall('link')} - {j.find('child').get('link') for j in tree.findall('joint')}
        if ref['base_link'] not in roots:
            raise ValueError('Scene robot base_link must be the URDF root')
        if backend not in record['backend_resources']:
            raise ValueError(f'No resources for execution backend {backend}')
        names = tuple(joint_names(component(robots[0], 'RobotDriver')))
        from planning.constraints.motion_limits import read_urdf_motion_limits
        timing = scene.setdefault('move_defaults', {}).setdefault('planning', {}).setdefault('time_parameterization', {})
        timing.update(read_urdf_motion_limits(urdf, names))
        active = {j.get('name') for j in ET.parse(urdf).getroot().findall('joint') if j.get('type') == 'revolute'}
        if not names or len(set(names)) != len(names) or set(names) != active:
            raise ValueError('RobotDriver joint_sequence must match URDF revolute joints')
        driver = component(robots[0], 'RobotDriver')
        initial = driver.get('now_joint_positions_rad')
        if initial is None:
            initial = driver.get('initial_joint_positions_rad')
        if initial is None:
            raise ValueError('Scene RobotDriver must define initial_joint_positions_rad')
        if set(initial) != set(names):
            raise ValueError('Scene current joint state must match joint_sequence')
        q = np.asarray([initial[name] for name in names], dtype=float)
        if q.shape != (len(names),) or not np.all(np.isfinite(q)):
            raise ValueError('Invalid initial_joints')
        ids, obj_names = set(), set()
        digest = hashlib.sha256(path.read_bytes() + runtime_bytes + urdf.read_bytes())
        digest.update(json.dumps({'move_defaults': scene['move_defaults'],
                                  'trajectory': scene['trajectory']}, sort_keys=True).encode('utf-8'))
        for obj in attachments:
            digest.update((root / component(obj, 'GripperModel')['urdf']).read_bytes())
        for obj in scene['objects']:
            name = obj['object_name_in_scene']
            if not isinstance(name, str) or not name or any(ch not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for ch in name):
                raise ValueError('Object names require ASCII letters, numbers, underscore or hyphen')
            if obj['object_id_in_scene'] in ids or obj['object_name_in_scene'] in obj_names:
                raise ValueError('Duplicate scene object ID/name')
            ids.add(obj['object_id_in_scene']); obj_names.add(obj['object_name_in_scene'])
            pose_matrix(physics_object(obj, root))
            if component(obj, 'EndEffectorModelRef'):
                raise ValueError('Articulated end effectors require a separate execution adapter')
            collider = component(obj, 'Collider')
            asset = component(obj, 'AssetRef').get('asset_path')
            if collider.get('enabled') is False:
                raise ValueError('Disabled colliders are not supported by this test pipeline')
            if collider.get('shape') in {'box', 'cylinder'}:
                if asset:
                    raise ValueError('Specify either primitive geometry or AssetRef, not both')
                size = np.asarray(collider['size'], dtype=float)
                if size.shape != (3,) or not np.all(np.isfinite(size)) or np.any(size <= 0):
                    raise ValueError('Primitive size must contain three positive dimensions')
                if collider['shape'] == 'cylinder' and not np.isclose(size[0], size[1]):
                    raise ValueError('Cylinder size is [radius, radius, full_height]')
            elif not component(obj, 'RobotModelRef') and not asset:
                raise ValueError('Environment requires a box collider or AssetRef')
            if asset:
                asset_path = (root / asset).resolve()
                if not asset_path.is_file():
                    raise FileNotFoundError(asset_path)
                if asset_path.suffix.lower() not in {'.urdf', '.obj', '.stl'}:
                    raise ValueError('Supported environment assets: URDF, OBJ, STL')
                digest.update(asset_path.read_bytes())
            collision_mesh = collider.get('collision_mesh')
            if collision_mesh:
                collision_path = (root / collision_mesh).resolve()
                if not collision_path.is_file():
                    raise FileNotFoundError(collision_path)
                if collision_path.suffix.lower() not in {'.obj', '.stl'}:
                    raise ValueError('Supported collision mesh assets: OBJ, STL')
                digest.update(collision_path.read_bytes())
        digest.update(json.dumps(record['backend_resources'][backend], sort_keys=True).encode())
        return ResolvedResources(path, scene, robots[0], urdf, root, names, q,
                                 backend, record['backend_resources'][backend], digest.hexdigest(), assembled)

    @staticmethod
    def validate_consistency(resources, kin, checker, backend):
        if checker.scene_file != resources.scene_file or checker.robot_urdf != resources.robot_urdf:
            raise ValueError('Collision resource mismatch')
        state = backend.get_state()
        if not np.allclose(state['joints'], resources.initial_joints, atol=1e-9):
            raise ValueError('Initial joint state mismatch')
        if tuple(state['joint_names']) != tuple(kin.robot.joint_names) or tuple(kin.robot.joint_names) != resources.joint_names:
            raise ValueError('Joint order mismatch')
        if not np.allclose(state['base_transform'], kin.robot.base_transform(state['joints']), atol=1e-9):
            raise ValueError('Robot base pose mismatch')
        q = state['joints']; fk = kin.forward(q); actual = backend.get_end_effector_pose()
        pos_error = float(np.linalg.norm(fk['position'] - actual['position']))
        rot_error = float(np.max(np.abs(fk['rotation_matrix'] - actual['rotation_matrix'])))
        if pos_error > 2e-6 or rot_error > 2e-6:
            raise ValueError(f'URDF/TCP mismatch: {pos_error}, {rot_error}')
        for obj in resources.scene['objects']:
            if obj is resources.robot_object:
                continue
            name = obj['object_name_in_scene']
            expected = pose_matrix(physics_object(obj, resources.asset_root))
            actual = state['objects'][name]
            if component(obj, 'ArticulatedModel') and getattr(checker, 'supports_articulated', False):
                if not np.allclose(actual['position'], expected[:3, 3], atol=1e-8):
                    raise ValueError(f'Articulated base pose mismatch: {name}')
                continue
            fcl_pose = checker._entities[name].transform if name in checker._entities else None
            if (fcl_pose is None or not np.allclose(actual['position'], expected[:3, 3], atol=1e-8)
                    or not np.allclose(Rotation.from_quat(actual['quaternion_xyzw']).as_matrix(), expected[:3, :3], atol=1e-8)
                    or not np.allclose(fcl_pose.translation, expected[:3, 3], atol=1e-8)
                    or not np.allclose(Rotation.from_quat(np.asarray(fcl_pose.rotation_wxyz)[[1, 2, 3, 0]]).as_matrix(), expected[:3, :3], atol=1e-8)):
                raise ValueError(f'Object mismatch: {name}')
            collider = component(obj, 'Collider')
            if collider.get('shape') in {'box', 'cylinder'}:
                expected_size = np.asarray(collider['size']) * np.asarray(
                    component(obj, 'Transform').get('scale', [1, 1, 1]))
                if collider['shape'] == 'cylinder':
                    expected_size = expected_size * [2, 2, 1]
                if not np.allclose(fcl_pose.scale, expected_size, atol=1e-8):
                    raise ValueError(f'FCL primitive dimensions mismatch: {name}')
        return {'fk_position_error_m': pos_error, 'fk_rotation_matrix_error': rot_error,
                'scene_id': resources.scene['scene_id'], 'fingerprint': resources.fingerprint}
