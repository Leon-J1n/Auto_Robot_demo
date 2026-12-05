import json
import os
import sqlite3
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from demo.tools.export_task_timing import export


def store(path, data, timestamp=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')
    if timestamp:
        os.utime(path, (timestamp, timestamp))
    return path


@pytest.fixture
def stack(tmp_path):
    root = tmp_path / 'workspace'
    run = root / 'req'
    store(run / 'commands.json', {'request_id': 'req', 'commands': [
        {'command_id': '1', 'skill_name': 'pick', 'parameters': {'target': 7}}]}, 112)
    store(run / 'object_name_mapping.json', [{'object_id': 7, 'original_name': 'Apple'}])
    out = run / 'output'
    store(out / 'commands/results.jsonl', {'command_id': '1', 'skill_name': 'pick', 'wall_s': 4,
          'success': True, 'vlm_request_s': .3, 'execution_result': {'execution_time': 1.1},
          'substeps': [{'execution_result': {'execution_time': .6}},
                       {'execution_result': {'execution_time': .5}}]})
    store(out / 'metrics/planning.jsonl', {'command_id': '1', 'skill_name': 'pick',
          'planning_preparation_s': 2})
    store(out / 'summary.json', {'request_id': 'req', 'success': True, 'command_count': 1,
          'planning_backend': 'cpu', 'timing_s': {'setup_including_perception': 3},
          'global_perception': {'elapsed_s': 1}}, 120)
    tasks = tmp_path / 'brain'
    store(tasks / 'session/traj_playback/7.json', {'accepted': True}, 123)
    users = tmp_path / 'users'
    store(users / 'u.json', {'auth_runtime': {'jobs_state': {'7': {'session_id': 'session',
          'client_request_id': 'client', 'conversation_id': 'chat', 'command': '取苹果',
          'commit_receipts': [{'transactionID': 'tx', 'status': 'committed'}]}},
          'conversations': {'chat': {'messages': [
              {'role': 'user', 'turnId': 'client', 'createdAt': '1970-01-01T00:01:40Z'},
              {'role': 'assistant', 'turnId': '7', 'createdAt': '1970-01-01T00:02:06Z'},
              {'role': 'user', 'turnId': 'other', 'createdAt': '1970-01-01T00:03:00Z'}]}}}})
    store(users / 'receipts/u/tx.json', {'status': 'committed'}, 121)
    result = {'metrics': {'task_timing': {'understand_plan_s': 5, 'acquire_lease_s': .3,
              'ols_check_s': 2, 'control_runs': [{'request_id': 'req'}]}}}
    with sqlite3.connect(tasks / 'agent_tasks.sqlite3') as db:
        db.execute('create table tasks(id, session, request_key, created, terminal, result, payload)')
        db.execute("insert into tasks values(7,'session','client',101,1,?,?)",
                   (json.dumps(result), json.dumps({'command': '取苹果'})))
    return SimpleNamespace(request_dir=None, tasks_dir=tasks, workspaces_dir=root, root=tmp_path,
                           gateway_users=users, output=tmp_path / 'test.xlsx', task=7)


def cells(path):
    with ZipFile(path) as archive:
        sheet = ET.fromstring(archive.read('xl/worksheets/sheet1.xml'))
        shared = ET.fromstring(archive.read('xl/sharedStrings.xml'))
    values = {}
    for cell in sheet.findall('.//{*}c'):
        value = cell.findtext('{*}v')
        if cell.get('t') == 's':
            value = ''.join(shared[int(value)].itertext())
        elif cell.get('t') == 'inlineStr':
            value = cell.findtext('{*}is/{*}t')
        elif value and cell.get('t') != 'str':
            value = float(value)
        values[cell.get('r')] = value
    return values


def test_export_preserves_boundaries_and_counts_substeps_once(stack):
    s = cells(export(stack))
    assert [s[f'B{i}'] for i in range(3, 10)] == [1, 11, 8, 1, 2, 3, 26]
    assert [s['B21'], s['B23'], s['B24']] == [2, .3, 3.7]
    assert s['B31'] == '不适用' and s['A35'] == '抓取苹果'
    assert [s['B36'], s['C36'], s['D36']] == pytest.approx([1.1, 2, .9])
    assert '0.300 秒' in s['A37']


def test_missing_gateway_keeps_control_data_and_unknown_delivery(stack):
    stack.gateway_users = stack.root / 'absent'
    s = cells(export(stack))
    assert s['A1'] == '任务：取苹果（CPU）'
    assert s['B9'] == '未单独计时' and s['B28'] == 4


def test_legacy_missing_timers_do_not_become_zero(stack):
    stack.request_dir = stack.workspaces_dir / 'req'
    summary = stack.request_dir / 'output/summary.json'
    raw = json.loads(summary.read_text())
    raw.pop('planning_backend')
    store(summary, raw, 120)
    (stack.request_dir / 'link_run.log').write_text('planning_mode|backend=gpu|source=explicit\n')
    (stack.request_dir / 'output/metrics/planning.jsonl').unlink()
    s = cells(export(stack))
    assert s['A1'].endswith('（GPU）') and s['B28'] == 4
    assert s['B31'] == s['C36'] == s['D36'] == '未单独计时'
    assert s['B36'] == pytest.approx(1.1)


def test_two_dispatches_count_agent_gap_and_repeat_local_command_ids(stack):
    from shutil import copytree

    second = stack.workspaces_dir / 'req2'
    copytree(stack.workspaces_dir / 'req', second)
    for relative, timestamp in [('commands.json', 121), ('output/summary.json', 122)]:
        file = second / relative
        store(file, {**json.loads(file.read_text()), 'request_id': 'req2'}, timestamp)
    os.utime(stack.gateway_users / 'receipts/u/tx.json', (123, 123))
    os.utime(stack.tasks_dir / 'session/traj_playback/7.json', (124, 124))
    with sqlite3.connect(stack.tasks_dir / 'agent_tasks.sqlite3') as db:
        result = json.loads(db.execute('select result from tasks where id=7').fetchone()[0])
        result['metrics']['task_timing']['control_runs'].append({'request_id': 'req2'})
        db.execute('update tasks set result=? where id=7', (json.dumps(result),))
    s = cells(export(stack))
    assert s['B4'] == 12 and s['B5'] == 9 and s['B9'] == 26
    assert s['A37'] == '2 个动作合计' and s['B28'] == 8
