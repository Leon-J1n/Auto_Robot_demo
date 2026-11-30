"""CuACD coordinate, cache, budget and failure isolation contracts (no GPU required)."""
from hashlib import sha256
from importlib.metadata import version
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import trimesh

from collision.assets import mesh as assets
from collision.assets.robot_visual import prepare_robot_visual_collisions


def fake_context(monkeypatch):
    context = Mock()
    context.__enter__ = Mock(return_value=context)
    context.__exit__ = Mock(return_value=False)
    context.check_mesh.return_value = {'needs_remesh': False}
    def decompose(vertices, faces, **kwargs):
        return [(vertices, faces, vertices, faces)]
    context.lookahead_decompose.side_effect = decompose
    factory = Mock(return_value=context)
    monkeypatch.setitem(sys.modules, 'cuacd', SimpleNamespace(Context=factory))
    return context, factory


def test_normalization_real_metric_and_coordinate_restore(monkeypatch):
    context, _ = fake_context(monkeypatch)
    mesh = trimesh.creation.box(extents=[.2, .4, .8])
    mesh.apply_translation([12, -7, 3])
    hulls = assets._cuacd_hulls_in_process(mesh, {'threshold': .008, 'real_metric': True,
        'preprocess_mode': 'auto'}, assets.cuacd_options())
    vertices, faces = context.lookahead_decompose.call_args.args
    assert vertices.dtype == np.float32 and vertices.flags.c_contiguous
    assert faces.dtype == np.int32 and faces.flags.c_contiguous
    assert np.max(np.ptp(vertices, axis=0)) == pytest.approx(2)
    assert context.lookahead_decompose.call_args.kwargs['threshold'] == pytest.approx(.02)
    np.testing.assert_allclose(hulls[0].bounds, mesh.bounds, atol=1e-7)
    context.preprocess.assert_not_called()
    context.__exit__.assert_called_once()


@pytest.mark.parametrize('mode,needs_remesh,expected', [
    ('auto', True, True), ('on', False, True), ('off', True, False)])
def test_preprocess_gate(monkeypatch, mode, needs_remesh, expected):
    context, _ = fake_context(monkeypatch)
    context.check_mesh.return_value = {'needs_remesh': needs_remesh}
    context.preprocess.side_effect = lambda v, f, **kw: (v, f)
    assets._cuacd_hulls_in_process(trimesh.creation.box(),
        {'threshold': .05, 'preprocess_mode': mode}, assets.cuacd_options())
    assert context.preprocess.called == expected


@pytest.mark.parametrize('options', [{'preprocess_resolution':30}, {'pool_bytes':0},
    {'width':500}, {'device':True}, {'merge_hulls':1}, {'unknown':1}])
def test_invalid_gpu_options(options):
    with pytest.raises(ValueError):
        assets.cuacd_options(options)


def test_default_cache_identity_is_backward_compatible(tmp_path):
    source = tmp_path / 'box.obj'
    trimesh.creation.box().export(source)
    old_identity = dict(schema=2, source=sha256(source.read_bytes()).hexdigest(),
        scale=[1., 1., 1.], settings=assets.SETTINGS, coacd=version('coacd'),
        trimesh=version('trimesh'))
    expected = sha256(json.dumps(old_identity, sort_keys=True).encode()).hexdigest()
    assert assets.prepare_mesh(source, cache_root=tmp_path/'cache').key == expected


def test_backend_cache_isolation_budgets_and_cache_hit(tmp_path, monkeypatch):
    source = tmp_path / 'torus.obj'
    trimesh.creation.torus(major_radius=.1, minor_radius=.025,
        major_sections=12, minor_sections=8).export(source)
    original = source.read_bytes()
    monkeypatch.setattr(assets, 'decomposition_version', lambda backend: 'test-version')
    parts = [trimesh.creation.icosphere(subdivisions=1, radius=.01) for _ in range(3)]
    for i, part in enumerate(parts):
        part.apply_translation([i*.05, 0, 0])
    gpu = Mock(return_value=parts)
    monkeypatch.setattr(assets, '_cuacd_hulls', gpu)
    options = dict(backend='cuacd', max_convex_hull=2, decimate=True, max_ch_vertex=8)
    result = assets.prepare_mesh(source, settings=options, cache_root=tmp_path/'cache')
    assert len(result.parts) == 2
    for path in result.parts:
        hull = trimesh.load(path, force='mesh')
        assert hull.is_volume and len(hull.vertices) <= 8
    assert assets.prepare_mesh(source, settings=options, cache_root=tmp_path/'cache') == result
    gpu.assert_called_once()
    changed = assets.prepare_mesh(source, settings={**options, 'cuacd': {'width': 24}},
        cache_root=tmp_path/'cache')
    assert changed.key != result.key
    assert source.read_bytes() == original
    result.parts[0].write_text('corrupt')
    with pytest.raises(ValueError, match='Invalid collision cache'):
        assets.prepare_mesh(source, settings=options, cache_root=tmp_path/'cache')


def test_minimum_volume_growth_budget_merge_respects_both_budgets():
    hulls = [trimesh.creation.icosphere(subdivisions=1, radius=.02) for _ in range(5)]
    for index, hull in enumerate(hulls):
        hull.apply_translation([index*.035, (index % 2)*.012, 0])
    parts = assets.bound_convex_parts(hulls, 2, 8, strategy='min_volume_growth')
    assert len(parts) == 2
    assert all(part.is_volume and len(part.vertices) <= 8 for part in parts)
    from scipy.spatial import ConvexHull
    points = np.vstack([h.vertices for h in hulls])
    covered = np.zeros(len(points), dtype=bool)
    for part in parts:
        equations = ConvexHull(part.vertices).equations
        covered |= np.all(points @ equations[:,:3].T + equations[:,3] <= 1e-8, axis=1)
    assert covered.all()


def test_robot_merge_strategy_participates_in_cache_identity(tmp_path, monkeypatch):
    source = tmp_path/'robot.urdf'
    source.write_text('<robot name="test"><link name="base"><visual>'
        '<geometry><box size=".1 .2 .3"/></geometry></visual></link></robot>')
    monkeypatch.setattr(assets, 'decomposition_version', lambda backend: 'test-version')
    monkeypatch.setattr('collision.assets.robot_visual.decomposition_version', lambda backend: 'test-version')
    nearest = prepare_robot_visual_collisions(source, {'backend':'cuacd'}, cache_root=tmp_path/'cache')
    minimum_growth = prepare_robot_visual_collisions(source, {
        'backend':'cuacd','budget_merge_strategy':'min_volume_growth'},cache_root=tmp_path/'cache')
    assert nearest != minimum_growth


def test_robot_link_override_accepts_cuacd_search_options(tmp_path, monkeypatch):
    source = tmp_path/'robot.urdf'
    source.write_text('<robot name="test"><link name="base"><visual>'
        '<geometry><box size=".1 .2 .3"/></geometry></visual></link></robot>')
    monkeypatch.setattr(assets, 'decomposition_version', lambda backend: 'test-version')
    monkeypatch.setattr('collision.assets.robot_visual.decomposition_version', lambda backend: 'test-version')
    path = prepare_robot_visual_collisions(source, {'backend':'cuacd','link_overrides':{
        'base':{'cuacd':{'merge_hulls':False},'budget_merge_strategy':'min_volume_growth'}}},
        cache_root=tmp_path/'cache')
    report=json.loads((path.parent/'manifest.json').read_text())
    assert report['identity']['options']['link_overrides']['base']['cuacd']['merge_hulls'] is False


@pytest.mark.parametrize('failure', ['crash', 'timeout'])
def test_worker_failure_does_not_publish_cache_or_fall_back(tmp_path, monkeypatch, failure):
    source = tmp_path/'torus.obj'
    trimesh.creation.torus(major_radius=1, minor_radius=.25).export(source)
    monkeypatch.setattr(assets, 'decomposition_version', lambda backend: 'test-version')
    if failure == 'crash':
        runner = Mock(return_value=SimpleNamespace(returncode=1, stderr=b'CUDA illegal memory access', stdout=b''))
    else:
        runner = Mock(side_effect=subprocess.TimeoutExpired('cuacd', 120))
    monkeypatch.setattr(assets.subprocess, 'run', runner)
    with pytest.raises(RuntimeError, match='CuACD generation'):
        assets.prepare_mesh(source, settings={'backend':'cuacd'}, cache_root=tmp_path/'cache')
    assert not list(tmp_path.rglob('manifest.json'))


def test_robot_backend_reaches_mesh_and_separates_cache(tmp_path, monkeypatch):
    source = tmp_path/'robot.urdf'
    source.write_text('<robot name="test"><link name="base"><visual>'
        '<geometry><box size=".1 .2 .3"/></geometry></visual></link></robot>')
    monkeypatch.setattr(assets, 'decomposition_version', lambda backend: 'test-version')
    monkeypatch.setattr('collision.assets.robot_visual.decomposition_version', lambda backend: 'test-version')
    cpu = prepare_robot_visual_collisions(source, cache_root=tmp_path/'cache')
    gpu = prepare_robot_visual_collisions(source, {'backend':'cuacd'}, cache_root=tmp_path/'cache')
    assert cpu != gpu
    record = json.loads((gpu.parent/'manifest.json').read_text())
    assert record['identity']['options']['backend'] == 'cuacd'
    link_key = record['links'][0]['cache_key']
    link = json.loads((tmp_path/'cache'/link_key/'manifest.json').read_text())
    assert link['identity']['backend'] == 'cuacd'


def test_worker_success_loads_geometry_and_sets_deadline(monkeypatch):
    original = trimesh.creation.box(extents=[.2, .3, .4])
    def run(command, **kwargs):
        with np.load(command[5], allow_pickle=False) as data:
            np.testing.assert_allclose(data['vertices'], original.vertices)
            np.savez(command[6], v0=data['vertices'], f0=data['faces'])
        assert kwargs['timeout'] == 120
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(assets.subprocess, 'run', run)
    result = assets._cuacd_hulls(original, assets.SETTINGS, assets.cuacd_options())
    np.testing.assert_allclose(result[0].bounds, original.bounds)


def test_relative_cache_root_produces_loadable_robot_paths(tmp_path, monkeypatch):
    import xml.etree.ElementTree as ET
    import mujoco
    monkeypatch.chdir(tmp_path)
    source = tmp_path/'robot.urdf'
    source.write_text('<robot name="test"><link name="base"><visual>'
        '<geometry><box size=".1 .2 .3"/></geometry></visual></link></robot>')
    output = prepare_robot_visual_collisions(source, cache_root='relative-cache')
    assert output.is_absolute()
    for node in ET.parse(output).findall('.//mesh'):
        assert __import__('pathlib').Path(node.get('filename')).is_absolute()
    assert mujoco.MjModel.from_xml_path(str(output)).ngeom > 0


@pytest.mark.skipif(__import__('os').environ.get('ROBOT_AGENT_CUACD_GPU_TESTS') != '1',
                    reason='Opt-in NVIDIA GPU asset-generation test')
def test_real_gpu_preserves_torus_hole_and_reuses_cache(tmp_path, monkeypatch):
    source = tmp_path/'torus.obj'
    trimesh.creation.torus(major_radius=.1, minor_radius=.025,
        major_sections=24, minor_sections=12).export(source)
    settings = dict(backend='cuacd', max_convex_hull=8, decimate=True, max_ch_vertex=64)
    result = assets.prepare_mesh(source, settings=settings, cache_root=tmp_path/'cache')
    from scipy.spatial import ConvexHull
    assert 1 < len(result.parts) <= 8
    for part in result.parts:
        hull = trimesh.load(part, force='mesh')
        assert hull.is_volume and len(hull.vertices) <= 64
        # The center of the ring must remain outside every collider.
        assert np.any(ConvexHull(hull.vertices).equations[:, 3] > 1e-6)
    monkeypatch.setattr(assets, '_cuacd_hulls', Mock(side_effect=AssertionError('Unexpected GPU call')))
    assert assets.prepare_mesh(source, settings=settings, cache_root=tmp_path/'cache') == result
