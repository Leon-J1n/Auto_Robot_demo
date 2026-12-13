"""Supervise the two speculative planners, including peers blocked on a full pipe."""
from collections import deque
from multiprocessing import Pipe, Process
from multiprocessing.connection import wait


class CandidateFailure(ValueError):
    def __init__(self, arm, error):
        self.error = dict(error, arm=arm)
        super().__init__(f"{arm}: {error.get('error_message') or error.get('message')}")


def _run_candidate(target, initializer, args, connection):
    try:
        if initializer is not None:
            initializer()
        target(*args, channel=connection)
    except Exception as exc:
        error = exc.error if isinstance(exc, CandidateFailure) else {'error_message': str(exc)}
        connection.send(('candidate_failed', error))
    else:
        connection.send(('candidate_done',))
    finally:
        connection.close()


class CandidateWorkers:
    def __init__(self, retryable=()):
        self.retryable = set(retryable)
        self.processes = []
        self.channels = []
        self.pending = []
        self.finished = set()

    def start(self, target, args, initializer=None):
        parent, child = Pipe()
        process = Process(target=_run_candidate, args=(target, initializer, args, child))
        try:
            process.start()
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()
        self.channels.append(parent)
        self.processes.append(process)
        self.pending.append(deque())

    def _poll(self):
        live = {channel: i for i, channel in enumerate(self.channels) if i not in self.finished}
        sentinels = {self.processes[i].sentinel: i for i in live.values()}
        ready = wait([*live, *sentinels])
        for endpoint in ready:
            if endpoint not in live:
                continue
            arm = live[endpoint]
            try:
                packet = endpoint.recv()
            except EOFError as exc:
                raise RuntimeError(f'arm{arm+1}: candidate worker exited without a final report') from exc
            if isinstance(packet, tuple) and isinstance(packet[0], str):
                if packet[0] == 'candidate_done':
                    self.finished.add(arm)
                    continue
                if packet[0] == 'candidate_failed':
                    raise CandidateFailure(f'arm{arm+1}', packet[1])
            if isinstance(packet, dict) and packet.get('error') and packet['command'] not in self.retryable:
                raise CandidateFailure(f'arm{arm+1}', dict(packet['error'], command_id=packet['command']))
            self.pending[arm].append(packet)
        for sentinel in ready:
            if sentinel in sentinels:
                arm = sentinels[sentinel]
                if arm not in self.finished and self.channels[arm] not in ready:
                    # A process can send its final packet just as wait returns.
                    if not self.channels[arm].poll():
                        raise RuntimeError(f'arm{arm+1}: candidate worker exited unexpectedly')

    def receive(self, arm):
        while not self.pending[arm]:
            if arm in self.finished:
                raise RuntimeError(f'arm{arm+1}: missing candidate packet')
            self._poll()
        return self.pending[arm].popleft()

    def finish(self):
        while len(self.finished) < len(self.processes):
            self._poll()
        for process in self.processes:
            process.join()

    def close(self):
        # Speculative workers may be in native planning, writing a large trace,
        # or waiting for an acknowledgement. None requires a graceful handshake.
        for process in self.processes:
            if process.is_alive():
                process.terminate()
        for process in self.processes:
            process.join(timeout=1.)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()
        for channel in self.channels:
            channel.close()
