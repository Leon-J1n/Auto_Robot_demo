"""Bounded recovery for missed object grasps and lost payloads."""
from demo.error_messages import error_from_exception


def lost_payload(row):
    error = row.get('error') or {}
    evidence = (error.get('evidence') or (error.get('details') or {}).get('evidence')
                or (row.get('grasp_verification') or {}).get('evidence') or {})
    if (not row.get('success') and error.get('error_code') in {'GRASP_FAILED', 'CONTACT_LOST'}
            and evidence.get('contact_lost')):
        return evidence.get('object_id')


def recovery_target(command, row, target_name):
    error = row.get('error') or {}
    if (not row.get('success') and command['skill_name'] == 'pick'
            and not command['parameters'].get('link')
            and error.get('error_code') == 'GRASP_NOT_CONFIRMED'
            and error.get('failed_stage') == 'grasp'):
        return target_name
    return lost_payload(row)


def holding_payload(controller, expected):
    return controller.held_name == expected and bool(controller.get_state().get('holding'))


def recover_payload(name, pick, lift_distance, first_attempt, run, sense, held, parent_id, *, on_attempt=None, retreat_after_release=False):
    """Return the number of attempts used, the per-action log and any terminal error."""
    records = []
    final_code = 'PAYLOAD_REGRASP_FAILED'
    for attempt in range(first_attempt, 4):
        if on_attempt is not None:
            on_attempt(attempt)
        prefix = f'{parent_id}.recovery{attempt}'
        def action(skill, parameters, phase=None):
            command = dict(command_id=f'{prefix}.{phase or skill}', skill_name=skill, parameters=parameters)
            try:
                result = run(command)
            except Exception as exc:
                result = dict(success=False, error=error_from_exception(exc, stage=skill))
            records.append(dict(command_id=command['command_id'], skill_name=skill,
                                success=bool(result.get('success')), error=result.get('error')))
            return result

        departure = [('release', {'settle_time': .25})]
        if retreat_after_release:
            departure.append(('retreat', {'target': pick['target']}))
        departure.append(('move_to', {'target': 'home', 'planning_method': 'joint'}))
        for skill, params in departure:
            result = action(skill, params)
            if not result.get('success'):
                return attempt, records, result['error']
        try:
            sense(prefix, pick['target'])
        except Exception as exc:
            cause = error_from_exception(exc, stage='perception')
            records.append(dict(command_id=prefix + '.sense', success=False, error=cause))
            if cause.get('error_code') == 'GRASP_LOCALIZATION_FAILED':
                final_code = ('PAYLOAD_NOT_FOUND' if cause.get('target_visible') is False
                              else 'PAYLOAD_REGRASP_FAILED')
                continue
            if cause.get('error_code') not in {'TARGET_NOT_FOUND', 'OBJECT_NOT_FOUND'}:
                return attempt, records, cause
            final_code = 'PAYLOAD_NOT_FOUND'
            continue
        records.append(dict(command_id=prefix + '.sense', success=True))
        result = action('approach', {'target': pick['target']})
        if result.get('success'):
            result = action('pick', dict(pick))
        if result.get('success'):
            records[-1]['holding_expected_payload'] = bool(held(name))
            if records[-1]['holding_expected_payload']:
                if not lift_distance:
                    # The main sequence supplies the lift after a failed pick or lift.
                    return attempt, records, None
                result = action('lift_up', {'distance': lift_distance})
                if result.get('success'):
                    records[-1]['holding_expected_payload'] = bool(held(name))
                if records[-1].get('holding_expected_payload'):
                    return attempt, records, None
        final_code = 'PAYLOAD_REGRASP_FAILED'
    return 3, records, dict(error_code=final_code, target_name=name, failed_stage='grasp_recovery',
                            error_message=f'{name} recovery exhausted after three attempts')
