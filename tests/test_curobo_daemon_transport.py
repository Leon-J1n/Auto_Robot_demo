"""Exercise authenticated local transport without importing GPU dependencies."""
import json
import socket
import threading
import queue
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from libraries.curobo import daemon_transport as transport
from libraries.curobo.client import CuroboClient


def test_windows_transport_reuses_endpoint_and_exchanges_requests(tmp_path, monkeypatch):
    monkeypatch.setattr(transport, 'os', SimpleNamespace(name='nt', replace=__import__('os').replace))
    path = tmp_path / 'worker.sock'
    server, token = transport.listen_daemon(path)
    failures = []

    def serve():
        try:
            for _ in range(2):
                conn, _ = server.accept()
                with conn, conn.makefile('r', encoding='utf-8') as reader:
                    assert transport.authenticate_daemon(conn, reader, token)
                    request = json.loads(reader.readline())
                    conn.sendall((json.dumps({'echo': request})+'\n').encode())
        except BaseException as exc:
            failures.append(exc)

    server.settimeout(5)
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        original = path.read_bytes()
        for value in ('first task', 'second task'):
            with transport.connect_daemon(path) as conn, conn.makefile('rb') as reader:
                conn.sendall((json.dumps(value)+'\n').encode())
                assert json.loads(reader.readline()) == {'echo': value}
        assert path.read_bytes() == original
        assert server.getsockname()[0] == '127.0.0.1'
    finally:
        thread.join(timeout=5)
        server.close()
    assert not thread.is_alive()
    assert not failures


def test_wrong_windows_token_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(transport, 'os', SimpleNamespace(name='nt', replace=__import__('os').replace))
    path = tmp_path / 'worker.sock'
    server, token = transport.listen_daemon(path)
    record = json.loads(path.read_text())
    record['token'] = 'wrong'
    path.write_text(json.dumps(record))
    results = []

    def serve():
        conn, _ = server.accept()
        with conn, conn.makefile('r', encoding='utf-8') as reader:
            results.append(transport.authenticate_daemon(conn, reader, token))

    server.settimeout(5)
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        with pytest.raises(OSError, match='authentication failed'):
            transport.connect_daemon(path)
    finally:
        thread.join(timeout=5)
        server.close()
    assert results == [False]


def test_persistent_read_timeout_reports_actual_stage(tmp_path, monkeypatch):
    client = CuroboClient({'cache_dir': str(tmp_path), 'persistent_worker': True})
    client.socket = Mock()
    client._socket_reader = Mock()
    client._socket_reader.readline.side_effect = socket.timeout('timed out')
    monkeypatch.setattr(client, '_start', lambda: setattr(client, 'last_stage', 'planner_initialization'))
    with pytest.raises(TimeoutError, match='planner_initialization') as error:
        client.call('prepare')
    assert error.value.curobo_error['error_code'] == 'CUROBO_TIMEOUT'
    assert client.socket is None


def test_task_mode_tracks_live_daemon_and_ignores_old_mode_file(tmp_path, monkeypatch):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from demo import run_demo
    from libraries.curobo import mode

    # Keep the endpoint short enough for a Unix socket on every test host.
    with TemporaryDirectory() as project:
        monkeypatch.setattr(mode, 'PROJECT', Path(project))
        monkeypatch.setattr(run_demo, '_run', lambda *args, gpu, **kwargs: gpu)
        cache = Path(project) / '.cache/curobo'
        cache.mkdir(parents=True)
        path = cache / 'worker.sock'
        saved = cache / 'mode.json'

        def run(**options):
            return run_demo.run('commands.json', output_dir=tmp_path / 'output', **options)

        saved.write_text('{"mode": "gpu"}')
        assert run() is False
        assert run(gpu=True) is True

        saved.write_text('{"mode": "cpu"}')
        server, token = transport.listen_daemon(path)
        server.settimeout(5)
        def accept_probe():
            conn, _ = server.accept()
            with conn, conn.makefile('r', encoding='utf-8') as reader:
                transport.authenticate_daemon(conn, reader, token)

        with server:
            thread = threading.Thread(target=accept_probe, daemon=True)
            thread.start()
            try:
                assert run() is True
                assert run(gpu=False) is False
            finally:
                thread.join(timeout=5)
        assert path.exists()  # Closed listener left its endpoint behind.
        assert run() is False
