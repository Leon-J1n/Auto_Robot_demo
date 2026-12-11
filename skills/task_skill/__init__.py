"""Composed robot tasks."""
from .Close import Close
from .Open import Open


def expand_handle_tasks(commands, *, task_types=None):
    if task_types is None:
        task_types = {'Open': Open, 'Close': Close}
    steps, owners = [], {}
    for command in commands:
        task_type = task_types.get(command['skill_name'])
        if task_type is None:
            steps.append(command)
            continue
        task = task_type(command)
        steps.extend(task.steps)
        owners.update((step['command_id'], task) for step in task.steps)
    return steps, owners

from .PickUp import PickUp
from .PlaceOn import PlaceOn


from .PickAndPlace import PickAndPlace


def expand_tasks(commands):
    steps, handles = expand_handle_tasks(commands)
    primitives, owners, transfers = [], {}, {}
    types = {'PickUp': PickUp, 'PlaceOn': PlaceOn, 'PickAndPlace': PickAndPlace}
    for cmd in steps:
        task_type = types.get(cmd['skill_name'])
        if task_type is None:
            primitives.append(cmd)
            continue
        task = task_type(cmd)
        if isinstance(task, PickAndPlace):
            transfers[task.pickup.steps[0]['command_id']] = task
            children = (task.pickup, task.place)
        else:
            children = (task,)
        for child in children:
            primitives.extend(child.steps)
            owners.update((step['command_id'], child) for step in child.steps)
    return primitives, handles, owners, transfers
