"""Manual lifecycle commands for the local cuRobo planning daemon."""
from __future__ import annotations

import argparse
import time
from pathlib import Path

from .client import PROJECT, start_persistent_daemon, stop_persistent_daemon
from .daemon_transport import connect_daemon


def _already_running(socket_path: Path) -> bool:
    if not socket_path.exists():
        return False
    try:
        connect_daemon(socket_path, timeout=.5).close()
        return True
    except OSError:
        return False


def _wait_warmup(log_path: Path, offset: int, deadline: float):
    """Watch worker.log for the boot warmup completion line appended after start."""
    while time.monotonic() < deadline:
        try:
            chunk = log_path.read_bytes()[offset:]
        except OSError:
            chunk = b''
        for line in chunk.decode('utf-8', 'ignore').splitlines():
            if line.startswith(('cuRobo boot warmup done', 'cuRobo boot warmup skipped')):
                return line
        time.sleep(.5)
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'stop'))
    parser.add_argument('--cache-dir', default=None)
    parser.add_argument('--warmup-wait', type=float, default=240.,
        help='seconds to wait for the boot warmup line after a fresh start (0 disables)')
    args = parser.parse_args()
    config = {'cache_dir': args.cache_dir} if args.cache_dir else {}
    if args.action == 'start':
        cache = Path(args.cache_dir) if args.cache_dir else PROJECT / '.cache/curobo'
        log_path = cache / 'worker.log'
        was_running = _already_running(cache / 'worker.sock')
        offset = log_path.stat().st_size if log_path.is_file() else 0
        started = time.monotonic()
        path = start_persistent_daemon(config)
        print(f'cuRobo daemon started in {time.monotonic()-started:.1f}s: {path}')
        if not was_running and args.warmup_wait > 0:
            line = _wait_warmup(log_path, offset, started + args.warmup_wait)
            if line is None:
                print(f'cuRobo boot warmup not reported within {args.warmup_wait:.0f}s; see {log_path}')
            else:
                print(f'{line} (worker fully ready {time.monotonic()-started:.1f}s after start)')
    else:
        stopped = stop_persistent_daemon(config)
        print('cuRobo daemon stopped' if stopped else 'cuRobo daemon was not running')


if __name__ == '__main__':
    main()
