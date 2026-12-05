"""Export one frontend task (or one standalone control run) to a timing workbook."""
import argparse
import json
import math
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .timing_workbook import write_report


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def records(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def measured(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
        raise ValueError(f'无效的计时值 {value!r}')
    return value


def total(values):
    values = list(values)
    return None if None in values else sum(values)


def interval(start, end):
    if start is None or end is None:
        return None
    if end < start:
        raise ValueError('时间边界倒序，请检查任务身份、文件修改时间和主机时钟')
    return end - start


def segment(value):
    # IDs in archived reports are data, never arbitrary filesystem paths.
    value = str(value)
    if not re.fullmatch(r'[\w.-]+', value) or value in {'.', '..'}:
        raise ValueError(f'无效的记录标识 {value!r}')
    return value


LABELS = {'approach': '接近{}', 'pick': '抓取{}', 'lift_up': '抬升', 'put': '放入{}',
          'retreat': '从{}撤回', 'move_to': '回到 {}'}
NAMES = {'Apple': '苹果', 'Tray': '托盘', 'Basket': '篮子'}


@dataclass
class Run:
    path: Path
    summary: dict
    backend: str
    actions: list
    vision: float | None
    start: float
    end: float


def load_run(path):
    out = path / 'output'
    summary = read(out / 'summary.json')
    cmd_file = path / 'commands.json'
    task = read(cmd_file)
    if task.get('request_id') != summary.get('request_id'):
        raise ValueError(f'{path} 的命令与执行结果不属于同一请求')
    commands = {str(c['command_id']): c for c in task['commands']}
    names_file = path / 'object_name_mapping.json'
    names = {str(o['object_id']): o['original_name'] for o in read(names_file)} if names_file.exists() else {}
    results = records(out / 'commands/results.jsonl') if (out / 'commands/results.jsonl').exists() else []
    metrics_file = out / 'metrics/planning.jsonl'
    metrics = {str(r['command_id']): r for r in records(metrics_file)} if metrics_file.exists() else {}
    if summary['command_count'] != len(results):
        raise ValueError(f'{path} 的动作记录不完整')
    backend = summary.get('planning_backend')
    if not backend:
        log = path / 'link_run.log'
        match = re.search(r'planning_mode\|backend=(cpu|gpu)\b', log.read_text(errors='replace')) if log.exists() else None
        backend = match[1] if match else '未知'
    actions = []
    for row in results:
        cid = str(row['command_id'])
        cmd = commands[cid]
        skill = row['skill_name']
        metric = metrics.get(cid, {})
        if skill != cmd['skill_name'] or metric.get('skill_name', skill) != skill:
            raise ValueError(f'动作 {cid} 的计时与命令不匹配')
        target = cmd.get('parameters', {}).get('target')
        name = names.get(str(target), str(target) if target is not None else '')
        label = LABELS.get(skill, skill + ' {}').format(NAMES.get(name, name)).strip()
        if not row.get('success'):
            label += '（失败）'
        times = []
        for motion in row.get('substeps') or [row]:
            result = motion.get('execution_result') or {}
            if result or motion.get('success'):
                times.append(measured(result.get('execution_time')))
            elif (motion.get('error') or {}).get('failed_stage') == 'execution':
                times.append(None)
        execution = total(times)
        plan = measured(metric.get('planning_preparation_s', row.get('planning_preparation_s')))
        wall = measured(row.get('wall_s'))
        if None not in (wall, plan, execution) and plan + execution > wall + 1e-7:
            raise ValueError(f'动作 {cid} 的规划和执行时间超出动作总用时')
        actions.append((label, wall, plan, execution))
    return Run(path, summary, backend.upper(), actions,
               total(measured(r.get('vlm_request_s', 0)) for r in results),
               cmd_file.stat().st_mtime, (out / 'summary.json').stat().st_mtime)


def task_record(directory, task_id):
    uri = (directory / 'agent_tasks.sqlite3').resolve().as_uri() + '?mode=ro'
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    try:
        sql = 'SELECT id, session, request_key, created, result, payload FROM tasks WHERE terminal=1'
        for row in db.execute(sql + (' AND id=?' if task_id else '') + ' ORDER BY created DESC',
                              (task_id,) if task_id else ()):
            result = json.loads(row['result'] or '{}')
            if (result.get('metrics', {}).get('task_timing', {}).get('control_runs')
                    or (result.get('executed') and (result.get('plan') or {}).get('commands'))):
                return dict(row), result
    finally:
        db.close()
    return None


def gateway_info(directory, record):
    sid, tid = record['session'], str(record['id'])
    for file in directory.glob('*.json'):
        state = read(file).get('auth_runtime', {})
        job = state.get('jobs_state', {}).get(tid, {})
        if job.get('session_id') != sid or job.get('client_request_id') != record['request_key']:
            continue
        messages = state.get('conversations', {}).get(job.get('conversation_id'), {}).get('messages', [])
        events = {(m.get('role'), str(m.get('turnId'))): datetime.fromisoformat(m['createdAt'].replace('Z', '+00:00')).timestamp()
                  for m in messages if m.get('createdAt')}
        return (job, events.get(('user', record['request_key'])), events.get(('assistant', tid)),
                directory / 'receipts' / file.stem)
    return {}, None, None, None


def frontend_data(args):
    directories = [args.tasks_dir] if args.tasks_dir else [args.root / p for p in
        ('var/webeditor/ols-latest-tasks', 'var/webeditor/tasks', 'output/brain')]
    found = []
    for directory in directories:
        if (directory / 'agent_tasks.sqlite3').is_file():
            record = task_record(directory, args.task)
            if record:
                found.append((record[0]['created'], directory, *record))
    if not found:
        raise ValueError('没有找到已完成的控制任务，请核对 --tasks-dir 和 --task，或使用 --request-dir')
    if args.task and len(found) > 1:
        raise ValueError('多个任务库中存在相同任务号，请用 --tasks-dir 指定')
    _, directory, record, result = max(found, key=lambda entry: entry[0])
    tid, sid = record['id'], segment(record['session'])
    job, sent, replied, receipts = gateway_info(args.gateway_users, record)
    m = result.get('metrics') or job.get('metrics') or {}
    timing = m.get('task_timing') or {}
    infos = timing.get('control_runs') or []
    ids = [segment(i['request_id']) for i in infos if i.get('request_id')]
    if not ids:
        ids = [segment((result.get('plan') or job.get('plan') or result)['request_id'])]
    runs = [load_run(args.workspaces_dir / rid) for rid in ids]
    if any(run.summary.get('request_id') != rid for rid, run in zip(ids, runs)):
        raise ValueError('控制端结果与前端请求 ID 不一致')
    times = []
    for receipt in job.get('commit_receipts') or result.get('commitReceipts') or []:
        if receipts and receipt.get('status') == 'committed':
            file = receipts / (segment(receipt['transactionID']) + '.json')
            if file.is_file() and file.stat().st_mtime >= runs[-1].end:
                times.append(file.stat().st_mtime)
    committed = max(times, default=None)
    playback = directory / sid / 'traj_playback' / f'{tid}.json'
    played = playback.stat().st_mtime if playback.is_file() and read(playback).get('accepted') else None
    # Inter-dispatch orchestration belongs to the Agent, not to control execution.
    gaps = sum(interval(a.end, b.start) for a, b in zip(runs, runs[1:]))
    elapsed = [interval(sent, record['created']), interval(record['created'], runs[0].start) + gaps,
               sum(interval(r.start, r.end) for r in runs), interval(runs[-1].end, committed),
               interval(committed, played), interval(played, replied)]
    title = job.get('command') or json.loads(record['payload']).get('command') or f'任务 {tid}'
    return tid, title, runs, m, elapsed, interval(sent, replied)


def export(args):
    if args.request_dir:
        run = load_run(args.request_dir)
        runs, title, tid, metrics = [run], run.summary.get('request_id') or run.path.name, None, {}
        elapsed, end_to_end = [None, None, interval(run.start, run.end), None, None, None], None
    else:
        tid, title, runs, metrics, elapsed, end_to_end = frontend_data(args)
    actions = [item for run in runs for item in run.actions]
    mode = '/'.join(dict.fromkeys(r.backend for r in runs))
    cells = {f'B{i}': v for i, v in enumerate(elapsed, 3)}
    status = '，未完成' if any(not r.summary.get('success') for r in runs) else ''
    cells['A1'] = f'任务：{title}（{mode}{status}）'
    cells['B9'] = ('SUM(B3:B8)', sum(elapsed)) if None not in elapsed else end_to_end
    cells['B15'], cells['B29'] = ('B4', elapsed[1]), ('B5', elapsed[2])
    t = metrics.get('task_timing') or {}
    cells['B13'] = measured(t.get('understand_plan_s'))
    prep = interval(cells['B13'], elapsed[1]) if cells['B13'] is not None else None
    cells['B14'] = ('B15-B13', prep)
    for addr, stage in [('B17', 'task_understanding'), ('B18', 'skill_planning')]:
        calls = [measured(c.get('elapsed_seconds')) for c in metrics.get('model_call_details', [])
                 if c.get('stage') == stage]
        cells[addr] = total(calls) if calls else None
    model_time = total([cells['B17'], cells['B18']])
    cells['B19'] = ('B13-SUM(B17:B18)', interval(model_time, cells['B13']))
    cells['B21'] = measured(t.get('ols_check_s'))
    pages = metrics.get('decomposition_pages') or []
    cells['B22'] = total(measured(p.get('call', {}).get('elapsed_seconds')) for p in pages) if pages else None
    cells['B23'] = measured(t.get('acquire_lease_s'))
    # With older records, uninstrumented prep remains in the residual.
    known = sum(cells[a] for a in ('B21','B22','B23') if cells[a] is not None)
    cells['B24'] = ('B14-SUM(B21:B23)', interval(known, prep))
    if any(cells[a] is None for a in ('B21','B22','B23')):
        cells['A24'] = '其余准备及下发衔接（含未单计项）'
    setup = total(r.summary.get('timing_s', {}).get('setup_including_perception') for r in runs)
    perception = total((r.summary.get('global_perception') or {}).get('elapsed_s') for r in runs)
    warm = total(0 if r.backend == 'CPU' else r.summary.get('timing_s', {}).get('gpu_warmup') for r in runs)
    cells.update(B31='不适用' if mode == 'CPU' else warm, B32=perception,
                 B33=interval(total([warm, perception]), setup), B27=setup,
                 B28=total(a[1] for a in actions))
    if cells['B33'] is not None:
        cells['B27'] = ('SUM(B31:B33)', setup)
    vision = total(r.vision for r in runs)
    parts = [f'视觉模型请求（{vision:.3f} 秒）'] if vision else []
    if 'GPU' in mode:
        parts.extend(['场景快照', 'worker 通信及场景转换'])
    parts.extend(['场景状态同步', '夹爪抓放与结果校验'])
    note = ('注：其余用时＝动作总用时－规划用时－MuJoCo 轨迹执行用时。\n'
            + '按动作可包括' + '、'.join(parts) + '等。')
    prefix = f'任务{tid}_' if tid else ''
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(title))[:80].rstrip('. ')
    output = args.output or runs[-1].path / 'output/metrics' / f'{prefix}{stem}_{mode.replace("/", "-")}用时统计.xlsx'
    write_report(output, cells, actions, note)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[3], help='部署根目录')
    select = parser.add_mutually_exclusive_group()
    select.add_argument('--task', type=int, help='前端任务号，默认最近完成的控制任务')
    select.add_argument('--request-dir', type=Path, help='仅统计一个控制请求目录')
    parser.add_argument('--tasks-dir', type=Path, help='包含 agent_tasks.sqlite3 的 Brain 数据目录')
    parser.add_argument('--gateway-users', type=Path, help='前端 gateway_users 目录')
    parser.add_argument('--workspaces-dir', type=Path, help='控制端各请求工作目录的父目录')
    parser.add_argument('--output', type=Path, help='目标 .xlsx，默认写入本次请求的 output/metrics/')
    args = parser.parse_args()
    if args.output and args.output.suffix.lower() != '.xlsx':
        parser.error('--output 请使用 .xlsx 文件名')
    args.gateway_users = args.gateway_users or args.root / 'web-frontend-master/var/gateway_users'
    args.workspaces_dir = args.workspaces_dir or (args.root / 'robot_agent_workspace'
        if (args.root / 'robot_agent_workspace').is_dir() else args.root / 'workspace')
    try:
        print(export(args).resolve())
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        parser.exit(1, f'导出失败：{exc}\n')


if __name__ == '__main__':
    main()
