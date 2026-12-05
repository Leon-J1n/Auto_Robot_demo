"""Local daemon transport: Unix sockets on POSIX, loopback TCP on Windows."""
import json
import os
from pathlib import Path
import secrets
import socket


def connect_daemon(path, timeout=2.0):
    path = Path(path)
    tcp = os.name == 'nt' or not hasattr(socket, 'AF_UNIX')
    if tcp:
        record = json.loads(path.read_text(encoding='utf-8'))
        address = ('127.0.0.1', int(record['port']))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    else:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        address = str(path)
    try:
        sock.settimeout(timeout)
        sock.connect(address)
        if tcp:
            sock.sendall((json.dumps({'token': record['token']}) + '\n').encode('utf-8'))
            if sock.recv(1) != b'1':
                raise OSError('cuRobo daemon authentication failed')
        return sock
    except BaseException:
        sock.close()
        raise


def daemon_is_running(path):
    """Probe the local worker endpoint without starting a worker or changing state."""
    try:
        with connect_daemon(path, timeout=.5):
            return True
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return False


def listen_daemon(path):
    path = Path(path)
    tcp = os.name == 'nt' or not hasattr(socket, 'AF_UNIX')
    server = socket.socket(socket.AF_INET if tcp else socket.AF_UNIX, socket.SOCK_STREAM)
    token = secrets.token_hex(32) if tcp else None
    try:
        server.bind(('127.0.0.1', 0) if tcp else str(path))
        server.listen(8)
        if tcp:
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps({'port': server.getsockname()[1], 'token': token}), encoding='utf-8')
            os.replace(temporary, path)
        else:
            os.chmod(path, 0o600)
        return server, token
    except BaseException:
        server.close()
        raise


def authenticate_daemon(conn, reader, token):
    if token is None:
        return True
    conn.settimeout(5.0)
    try:
        line = reader.readline(1024)
        supplied = json.loads(line).get('token', '')
        if not isinstance(supplied, str) or not secrets.compare_digest(supplied, token):
            return False
        conn.sendall(b'1')
        conn.settimeout(None)
        return True
    except (OSError, ValueError):
        return False
