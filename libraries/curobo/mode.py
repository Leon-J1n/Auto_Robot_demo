"""Switch the default planning mode used by task runner processes."""
from __future__ import annotations

import argparse

from .client import PROJECT, start_persistent_daemon, stop_persistent_daemon
from .daemon_transport import daemon_is_running


def get_mode() -> str:
    return 'gpu' if daemon_is_running(PROJECT / '.cache/curobo/worker.sock') else 'cpu'


def set_mode(mode: str) -> str:
    mode = mode.lower()
    if mode not in {'cpu', 'gpu'}:
        raise ValueError('mode must be cpu or gpu')
    if mode == 'gpu':
        path = start_persistent_daemon()
        return f'gpu mode enabled; cuRobo daemon listening at {path}'
    stop_persistent_daemon()
    return 'cpu mode enabled; cuRobo daemon stopped'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('cpu', 'gpu', 'status'))
    args = parser.parse_args()
    print(f'planning mode: {get_mode()}' if args.mode == 'status' else set_mode(args.mode))


if __name__ == '__main__':
    main()
