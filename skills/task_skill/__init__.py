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
from .Pour import Pour


def expand_dual_tasks(commands, scene):
    steps = []
    completion_ids = {}
    last_dual_task = None
    authored_ids = {cmd['command_id'] for cmd in commands}
    if len(authored_ids) != len(commands):
        raise ValueError('Duplicate command ID')
    for cmd in commands:
        cid = cmd['command_id']
        if last_dual_task is not None and last_dual_task not in cmd.get('depends_on', []):
            cmd = {**cmd, 'depends_on': [*cmd.get('depends_on', []), last_dual_task]}
        if cmd['skill_name'] == 'Pour':
            pour = Pour(cmd, scene)
            steps.extend(pour.steps)
            completion_ids[cid] = pour.completion_ids
            last_dual_task = cid
        elif (cmd['skill_name'] == 'move_to' and cmd.get('arm') == 'both'
              and cmd['parameters'].get('target') == 'home'):
            homes = [dict(cmd, command_id=f'{cid}.{arm}', arm=arm) for arm in ('arm1', 'arm2')]
            steps.extend(homes)
            completion_ids[cid] = [home['command_id'] for home in homes]
            last_dual_task = cid
        else:
            steps.append(cmd)
    # A dependency on a dual-arm command joins both of its terminal motions.
    for step in steps:
        if step['command_id'] in completion_ids:
            raise ValueError(f"Expanded command ID conflicts with task {step['command_id']}")
    return [dict(step, depends_on=[child for dep in step.get('depends_on', [])
                                   for child in completion_ids.get(dep, [dep])]) for step in steps]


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
