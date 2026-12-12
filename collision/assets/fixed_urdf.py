"""Bake scene scale into URDF geometry shared by collision and simulation."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
import xml.etree.ElementTree as ET

import numpy as np
from scipy.spatial.transform import Rotation


def _numbers(values):
    return ' '.join(format(float(value), '.17g') for value in values)


def _vector(value):
    values = np.array(value.split(), dtype=float)
    if values.shape != (3,) or not np.isfinite(values).all():
        raise ValueError(f'Invalid URDF vector: {value}')
    return values


def _scale_origin(element, stretch):
    """Return the scale tensor in the child frame, retaining its rotation."""
    origin = element.find('origin')
    if origin is None:
        return stretch
    origin.set('xyz', _numbers(stretch @ _vector(origin.get('xyz', '0 0 0'))))
    rotation = Rotation.from_euler('xyz', _vector(origin.get('rpy', '0 0 0'))).as_matrix()
    return rotation.T @ stretch @ rotation


def _scale_geometry(element, stretch):
    stretch = _scale_origin(element, stretch)
    factors = np.diag(stretch)
    if not np.allclose(stretch, np.diag(factors), atol=1e-10, rtol=0):
        raise ValueError('Scaled fixed URDF geometry requires shear in its local frame')
    geometry = element.find('geometry')
    if geometry is None or len(geometry) != 1:
        raise ValueError('Expected one fixed URDF geometry')
    shape = geometry[0]
    if shape.tag == 'mesh':
        shape.set('scale', _numbers(factors * _vector(shape.get('scale', '1 1 1'))))
    elif shape.tag == 'box':
        shape.set('size', _numbers(factors * _vector(shape.attrib['size'])))
    elif shape.tag == 'cylinder' and np.isclose(factors[0], factors[1], rtol=1e-10):
        shape.set('radius', str(float(shape.attrib['radius']) * factors[0]))
        shape.set('length', str(float(shape.attrib['length']) * factors[2]))
    elif shape.tag == 'sphere' and np.allclose(factors, factors[0], rtol=1e-10):
        shape.set('radius', str(float(shape.attrib['radius']) * factors[0]))
    else:
        raise ValueError(f'Fixed URDF {shape.tag} cannot represent local scale {factors.tolist()}')


def scaled_fixed_urdf(source, scale, cache):
    return _scaled_urdf(source, scale, cache, articulated=False)


def _scaled_urdf(source, scale, cache, *, articulated):
    source = Path(source).resolve()
    root = ET.parse(source).getroot()
    links = {link.attrib['name']: link for link in root.findall('link')}
    children = {}
    child_links = set()
    for joint in root.findall('joint'):
        if not articulated and joint.get('type') != 'fixed':
            raise ValueError(f'Scaled articulated URDF is unsupported: {source.name}, joint {joint.get("name")}')
        if joint.get('type') == 'prismatic':
            limit = joint.find('limit')
            if limit is not None:
                for key in ('lower', 'upper'):
                    if key in limit.attrib:
                        limit.set(key, str(float(limit.attrib[key]) * scale[0]))
        parent, child = (joint.find(key).attrib['link'] for key in ('parent', 'child'))
        if parent not in links or child not in links or child in child_links:
            raise ValueError(f'Invalid fixed URDF joint tree: {source}')
        child_links.add(child)
        children.setdefault(parent, []).append((joint, child))
    roots = links.keys() - child_links
    if len(roots) != 1:
        raise ValueError(f'Expected one fixed URDF root: {source}')
    pending = [(next(iter(roots)), np.diag(scale))]
    visited = set()
    while pending:
        name, stretch = pending.pop()
        visited.add(name)
        link = links[name]
        for geom in link.findall('visual') + link.findall('collision'):
            _scale_geometry(geom, stretch)
        inertial = link.find('inertial')
        if inertial is not None:
            local = _scale_origin(inertial, stretch)
            tensor = inertial.find('inertia')
            if tensor is not None:
                # Transform the second mass moments, retaining the authored mass.
                inertia = np.array([[float(tensor.attrib['i' + ''.join(sorted((a, b)))])
                                     for b in 'xyz'] for a in 'xyz'])
                moments = np.eye(3) * np.trace(inertia) / 2 - inertia
                moments = local @ moments @ local.T
                inertia = np.eye(3) * np.trace(moments) - moments
                for i, a in enumerate('xyz'):
                    for j in range(i, 3):
                        tensor.set('i' + a + 'xyz'[j], str(inertia[i, j]))
        for joint, child in children.get(name, ()):
            pending.append((child, _scale_origin(joint, stretch)))
    if visited != links.keys():
        raise ValueError(f'Disconnected fixed URDF joint tree: {source}')
    for asset in [*root.iter('mesh'), *root.iter('texture')]:
        filename = asset.get('filename')
        if filename:
            path = (source.parent / filename).resolve()
            if not path.is_file():
                raise ValueError(f'Unresolved fixed URDF asset: {filename}')
            asset.set('filename', str(path))

    data = ET.tostring(root, encoding='utf-8', xml_declaration=True)
    path = Path(cache) / (sha256(data).hexdigest() + '.urdf')
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as staging:
            staging.write(data)
        Path(staging.name).replace(path)
    return path


def physics_object(obj, asset_root):
    """Create a geometry-consumer view; keep public scale and MetadataRef intact."""
    props = {c['component_type']: c['properties'] for c in obj.get('components', [])}
    asset = props.get('AssetRef', {}).get('asset_path', '')
    if not asset or Path(asset).suffix.lower() != '.urdf':
        return obj
    scale = np.asarray(props.get('Transform', {}).get('scale', [1, 1, 1]), dtype=float)
    if scale.shape != (3,) or not np.isfinite(scale).all() or np.any(scale <= 0):
        raise ValueError('Transform scale requires three finite positive values')
    if np.array_equal(scale, [1, 1, 1]):
        return obj
    robot = any(key in props for key in ('RobotModelRef', 'RobotAttachment', 'GripperModel'))
    articulated = bool(props.get('ArticulatedModel'))
    dynamic = props.get('RigidBody', {}).get('dynamic') or props.get('RobotDriver', {}).get('joint_sequence')
    if robot or (articulated and not np.allclose(scale, scale[0])) or (dynamic and not articulated):
        raise ValueError(f'Scaled articulated or dynamic URDF is unsupported: {obj.get("object_name_in_scene")}')
    from collision.assets.mesh import CACHE_ROOT
    path = _scaled_urdf(Path(asset_root) / asset, scale, CACHE_ROOT / 'fixed_urdf', articulated=articulated)
    result = deepcopy(obj)
    for entry in result['components']:
        if entry['component_type'] == 'AssetRef':
            entry['properties']['asset_path'] = str(path)
        elif entry['component_type'] == 'Transform':
            entry['properties']['scale'] = [1, 1, 1]
    return result
