"""Lossless, versioned updates of the runtime collision scene used by the GPU."""
from uuid import uuid4


def _changes(old, new, path=()):
    if old is new:
        return
    if isinstance(old, dict) and isinstance(new, dict):
        for key in old.keys() - new.keys():
            yield [(*path, key)]
        for key, value in new.items():
            if key in old:
                yield from _changes(old[key], value, (*path, key))
            else:
                yield [(*path, key), value]
    elif path in {('bodies',), ('geometries',)}:
        for i, (before, after) in enumerate(zip(old, new)):
            yield from _changes(before, after, (*path, i))
        for i in range(len(old) - 1, len(new) - 1, -1):
            yield [(*path, i)]
        for i in range(len(old), len(new)):
            yield [(*path, i), new[i]]
    elif old != new:
        yield [path, new]


class SceneBaseline:
    """A producer's immutable snapshot, or a worker's decoded private copy."""

    def __init__(self):
        self.revision = None
        self.snapshot = None

    def message(self, current, *, full=False):
        if full or self.revision is None:
            return {'revision': uuid4().hex, 'full': current}
        edits = list(_changes(self.snapshot, current))
        return {'revision': uuid4().hex if edits else self.revision,
                'base': self.revision, 'edits': edits}

    def accept(self, message):
        if 'full' in message:
            current = message['full']
        else:
            if self.revision is None or message['base'] != self.revision:
                return False
            # Copy each touched container once. A failed patch can never partly
            # overwrite the last accepted revision.
            current = self.snapshot.copy()
            copies = {(): current}
            for path, *value in message['edits']:
                parent = current
                for i, key in enumerate(path[:-1], 1):
                    prefix = tuple(path[:i])
                    if prefix not in copies:
                        copies[prefix] = parent[key].copy()
                        parent[key] = copies[prefix]
                    parent = copies[prefix]
                if value:
                    if isinstance(parent, list) and path[-1] == len(parent):
                        parent.append(value[0])
                    else:
                        parent[path[-1]] = value[0]
                else:
                    del parent[path[-1]]
        self.snapshot = current
        self.revision = message['revision']
        return True
