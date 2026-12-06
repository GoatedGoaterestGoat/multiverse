"""Check deliveries, retry failures, or dismiss failures and uncertainty without resending."""
import sys
from ..plugins import access
from .. import display, harnesses, store, universe
from ..runtime import agent_policy, native
from ..universe import agents, focus, mailbox
from ._common import delivery_summary, delivery_waits_for_restart
from ._messaging import delivery_advice_state, delivery_line


def configure(parser):
    parser.add_argument('agent')
    parser.add_argument('--json', action='store_true', help='Return the original delivery evidence as JSON')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true',
                      help='Report failures and reconcile pending, uncertain or accepted deliveries, without submitting')
    mode.add_argument('--dismiss', action='store_true', help='Check existing evidence, then dismiss failures and uncertainty without resending; leave pending or confirmed messages unchanged')
    mode.add_argument('--retry', action='store_true', help='Retry reported failures; accepted or uncertain submissions are not resent')


def run(root=None, *, agent, retry=False, check=False, dismiss=False, json=False, _present=None, _present_error=None):
    if sum(bool(value) for value in (retry, check, dismiss)) != 1:
        raise ValueError('Choose exactly one of --check, --retry or --dismiss')
    access.require('observe' if check else 'act', f'deliver {agent}')
    root = universe.resolve(root)
    directory = agents.directory(root, agent)
    if dismiss:
        # Serialize with send/retry, but let each read acquire its ordinary
        # launch/delivery locks. Taking those here would deadlock native.deliver.
        with store.lock(directory / '.send.lock'):
            return _run(root, directory, check=True, dismiss=True, _present=_present, _present_error=_present_error)
    return _run(root, directory, retry=retry, check=check, _present=_present, _present_error=_present_error)


def _run(root, directory, *, retry=False, check=False, dismiss=False, _present=None, _present_error=None):
    properties = store.read(directory / 'properties.json')
    name = properties['name']
    facts = agents.runtime(directory)
    launch_id = facts.get('launch_id')
    native_id = properties.get('native_session_id')
    restart = None
    if check and not dismiss:
        problem = native.connection_problem(root, properties, facts, directory=directory, restart_only=True)
        if problem is not None:
            restart = display.restart_required_line(name, problem.reason)
    history = mailbox.inbox(directory, limit=None, all_messages=True)['messages']
    if dismiss:
        history = [message for message in history if mailbox.dismissible(message, message['tracking'])]
    held = focus.current(directory) if retry else None
    retryable = [message for message in history if message.get('schema') == 2
                 and message.get('delivery') in ('steer', 'follow-up')
                 and not message['tracking'].get('uncheckable_reported_at')
                 and not message['tracking'].get('dismissed_at')
                 and not mailbox.failed_copy_read(message['tracking'])
                 and message['tracking']['submission_state'] in ('failed', 'launch-only')] if held else []
    # A focus holds only agents' messages: a person's or a plugin's is retried, an agent's waits for the unfocus.
    # An agent running the retry is an agent sending: everything waits.
    from ..runtime.agent_identity import runs_in_agent
    by_agent = runs_in_agent(root=root)
    holds = (lambda message: True) if by_agent else (lambda message: focus.holds(message.get('from')))
    if (retryable and all(holds(message) for message in retryable)
            and not any(mailbox.failed_copy_read(message['tracking'])
                        and not message['tracking'].get('inbox_read_reported_at')
                        and not message['tracking'].get('dismissed_at') for message in history)):
        return _focused(name, held, [], _present_error or _present, waiting=len(retryable), by_agent=by_agent)
    waiting = 0
    results = []
    finalized = 0
    counts = {}
    details = []
    running = None
    cannot_wake = finishing = False

    def report_inbox_read(message):
        nonlocal finalized
        if dismiss:
            return
        if not mailbox.claim_inbox_read_report(directory, message['id']):
            finalized += int(retry)
            return
        receipt = native.inbox_read_receipt(message['id'], retry=retry)
        results.append({**{key: message[key] for key in ('at', 'text', 'delivery') if key in message},
                        **delivery_summary(receipt)})
        if check:
            counts['read in inbox'] = counts.get('read in inbox', 0) + 1
        if _present:
            line = delivery_line(name, receipt, retry=retry)
            if check:
                details.append((_present, line))
            else:
                _present(line)

    for message in history:
        if message.get('schema') != 2 or message.get('delivery') not in ('steer', 'follow-up'):
            continue
        tracking = message['tracking']
        if tracking.get('dismissed_at'):
            finalized += int(retry)
            continue
        if mailbox.failed_copy_read(tracking):
            if tracking.get('inbox_read_reported_at'):
                finalized += int(retry)
            else:
                report_inbox_read(message)
            continue
        final_lineage = bool(tracking.get('uncheckable_reported_at'))
        state = tracking['submission_state']
        if retry and final_lineage:
            finalized += 1
            continue
        if check and state == 'cancelled' and tracking.get('cancelled_reported_at'):
            continue
        if check and tracking.get('uncheckable_reported_at'):
            continue
        cancelled_copy = (retry and state == 'cancelled' and not tracking.get('cancelled_reported_at')
                          and mailbox.failed_inbox_status(directory, message, tracking) == 'waiting')
        accepted = False
        outside_lineage = False
        try:
            # Revisit older acceptances only where the harness can still settle
            # them: a native queue receipt, or evidence for the same conversation.
            attempts = tracking.get('attempts') or [{}]
            evidence = tracking.get('native_receipt')
            confirmed = isinstance(evidence, dict) and evidence.get('transcript_confirmed') is True
            target = tracking.get('target_session') or message.get('target_session')
            outside_lineage = bool(state != 'cancelled' and not confirmed and target and target != native_id
                                   and not native._session_changes(directory, properties, target))
            accepted = check and state == 'accepted' and not confirmed and tracking.get('delivery_method') != 'resume_prompt'
            # A started wake that kept its exact prompt evidence is settled by --check;
            # older wakes without it stay out, as before.
            started_wake = (check and state == 'accepted' and not confirmed
                            and tracking.get('delivery_method') == 'resume_prompt'
                            and isinstance(tracking.get('wake_prompt_context'), dict))
            if accepted:
                same_session = bool(native_id and target == native_id)
                owned_earlier = bool(target and target != native_id and not outside_lineage)
                queued = (same_session or owned_earlier) and isinstance(evidence, dict) and evidence.get('queued_submission_id') and attempts[-1].get('native_session_id') == target
                old_evidence = False
                if same_session and attempts[-1].get('launch_id') != launch_id and not queued:
                    adapter = harnesses.load(root, properties['harness'])
                    old_evidence = native.adapter_hook(adapter, 'accepted_message_evidence') is not None
                accepted = bool(attempts[-1].get('launch_id') == launch_id or queued or old_evidence or outside_lineage)
            accepted = accepted or started_wake
            if not outside_lineage and not accepted and not cancelled_copy and state not in (('failed', 'launch-only') if retry else ('failed', 'pending', 'submitting', 'unknown', 'cancelled')):
                continue
            final = (native.finalize_launch_only(root, directory, message['id'])
                     if state in ('failed', 'pending') and not outside_lineage and not final_lineage else None)
            if final is not None and retry and final.get('value', {}).get('final') is True:
                finalized += 1
                continue
            if outside_lineage:
                # Recheck the pointer under the launch lock before claiming a
                # once-only diagnostic; this history snapshot can predate a rebind.
                receipt = native.deliver(root, directory.name, message['id'], check=True)
            elif state == 'cancelled':
                claimed = mailbox.claim_cancelled_report(directory, message['id'])
                if claimed is None:
                    continue
                receipt = {**(claimed.get('last_receipt') or {}),
                           'state': 'cancelled', 'ok': False, 'reused': True}
            elif final is not None:
                receipt = final
            elif retry:
                with store.lock(directory / '.send.lock'):
                    # A focus takes the send lock to start, so one that started after the check above holds back
                    # an agent's message here, before it is submitted.
                    held = focus.current(directory)
                    if held and holds(message):
                        waiting += 1
                        continue
                    if state == 'launch-only' and not native.reopen_launch_only(root, directory, message['id']):
                        finalized += 1
                        continue
                    receipt = native.send_or_wake(root, directory.name, message['id'], retry=True)
            elif state == 'failed' and not native.receipt_failure(tracking):
                previous = attempts[-1]
                receipt = {**previous, 'state': 'error', 'ok': False,
                           'reason': previous.get('reason') or 'Message was not delivered',
                           'value': {**(previous.get('value') if isinstance(previous.get('value'), dict) else {}),
                                     'definite_failure': True}}
            else:
                receipt = native.deliver(root, directory.name, message['id'], check=True)
        except access.Denied:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            receipt = {'state': 'error', 'reason': str(error), 'ok': False, 'value': {'check_error': True,
                       **({'repair_journal': str(error.file)} if isinstance(error, agents.sessions.JournalError) else {})}}
        if receipt.get('state') == 'read':
            report_inbox_read(message)
            continue
        if check and state != 'cancelled' and receipt.get('state') == 'cancelled':
            # Another checker may have selected the same still-accepted snapshot.
            if mailbox.claim_cancelled_report(directory, message['id']) is None:
                continue
        uncheckable = isinstance(receipt.get('value'), dict) and receipt['value'].get('outside_lineage') is True
        if uncheckable and mailbox.claim_uncheckable_report(directory, message['id']) is None:
            continue
        summary = delivery_summary(receipt)
        if cancelled_copy and receipt.get('state') == 'cancelled':
            summary['ok'] = True  # Reporting the final copy does not attempt a retry.
        if retry and uncheckable:
            # Reporting a final is not a failed submission. Keep its original
            # delivery evidence, but count it with previously reported finals.
            finalized += 1
            summary['ok'] = True
        category = _check_state(receipt, accepted=accepted) if check else None
        retirement = None
        previous_refusal = False
        if (category == 'not delivered' and not dismiss and state == 'failed' and not uncheckable
                and receipt.get('state') in ('error', 'unavailable')):
            previous_refusal = mailbox.retirement_refusal(tracking)
            retirement = agent_policy.retirement_delivery_advice(root, properties, message.get('from'), previous_refusal)
        notices = display.notice_lines(receipt.get('notices'), [retirement])
        if notices:
            summary['notices'] = notices
        if accepted and not uncheckable and receipt.get('state') not in ('error', 'cancelled'):
            # Missing evidence for an accepted message is not a failure.
            summary['ok'] = True
        results.append({**{key: message[key] for key in ('at', 'text', 'delivery') if key in message}, **summary})
        if check:
            counts[category] = counts.get(category, 0) + 1
        historical = isinstance(receipt.get('value'), dict) and receipt['value'].get('historical_conversation') is True
        if _present and (category != 'confirmed' or historical) and (not dismiss or uncheckable or receipt.get('state') == 'cancelled'):
            _, current = mailbox.message_record(directory, message['id'])
            failed_inbox = (mailbox.failed_inbox_status(directory, message, current)
                            if receipt.get('state') in ('error', 'unavailable', 'cancelled') else None)
            present = _present_error if summary.get('ok') is False and _present_error else _present
            # A check can share one observation. A retry may have started a new launch before the next failure.
            if retirement:
                line = f'{name}: message not delivered. {retirement}'
                if failed_inbox == 'waiting':
                    line += f" It is waiting in {name}'s inbox."
            else:
                if not restart and receipt.get('state') in ('error', 'unavailable') and (retry or running is None):
                    running, cannot_wake, finishing = delivery_advice_state(directory, root=root if check else None)
                shown = receipt
                evidence = receipt.get('value')
                if previous_refusal and isinstance(evidence, dict) and evidence.get('definite_failure'):
                    shown = {**receipt, 'reason': 'A previous delivery was blocked by retirement',
                             'value': {'definite_failure': True, 'retirement_refused': True}}
                line = delivery_line(name, shown, delivery=message['delivery'], check=check, retry=retry, accepted=accepted,
                                     wake=current.get('delivery_method') == 'resume_prompt', text=message['text'],
                                     failed_inbox=failed_inbox, running=running, cannot_wake=cannot_wake,
                                     finishing=finishing, restart_reported=bool(restart))
            line = display.with_notices(line, receipt)
            if check:
                details.append((present, line))
            else:
                present(line)
    if dismiss:
        # A startup worker may finish while evidence is read. Never dismiss a
        # message that was pending (or otherwise ineligible) in our snapshot.
        with store.lock(directory / '.launch.lock'), store.lock(directory / '.delivery.lock'):
            dismissed = mailbox.dismiss_messages(directory, {message['id'] for message in history})
        failures, unconfirmed = len(dismissed['failures']), len(dismissed['unconfirmed'])
        confirmed = counts.get('confirmed', 0)
        if _present:
            if confirmed:
                _present(f'{name}: {confirmed} {"message" if confirmed == 1 else "messages"} confirmed in '
                         f'{"its conversation" if confirmed == 1 else "their conversations"}; not dismissed.')
            if failures:
                line = f'{name}: {failures} delivery {"failure" if failures == 1 else "failures"} dismissed; kept in history. Nothing resent.'
                if inbox_count := len(dismissed['inbox']):
                    line += (f" {inbox_count} of the messages just dismissed {'is' if inbox_count == 1 else 'are'} "
                             f"still waiting in {name}'s inbox.")
                _present(line)
            if unconfirmed:
                _present(f'{name}: {unconfirmed} unconfirmed {"message" if unconfirmed == 1 else "messages"} dismissed; '
                         f'{"it" if unconfirmed == 1 else "they"} may still have arrived. Kept in history. Nothing resent.')
            for present, line in details:
                present(line)  # A proven loss or out-of-lineage diagnostic is still reported exactly once.
            if not (confirmed or failures or unconfirmed or details):
                _present(f'{name}: no failed or unconfirmed messages to dismiss.')
        return {'messages': results, 'confirmed': confirmed, 'dismissed': failures + unconfirmed,
                'dismissed_failures': failures, 'dismissed_unconfirmed': unconfirmed, 'ok': True}
    if _present and restart:
        _present(f'{name}: {restart}')
    if _present and check and results:
        order = ('confirmed', 'read in inbox', 'accepted without confirmation', 'waiting for restart', 'pending',
                 'not delivered', 'uncertain', 'could not check')
        _present(f'{name}: ' + ', '.join(f'{counts[state]} {state}' for state in order if counts.get(state)) + '.')
        for present, line in details:
            present(line)
    if waiting:
        return {**_focused(name, held or focus.current(directory), results, _present_error or _present,
                           waiting=waiting, by_agent=by_agent), **({'finalized': finalized} if finalized else {})}
    if _present and finalized:
        _present(f'{name}: {finalized} earlier {"message is" if finalized == 1 else "messages are"} final' +
                 ('; nothing to retry.' if not results else '.'))
    elif _present and not results:
        _present(f'{name}: no messages to {"retry" if retry else "check"}.')
    return {'messages': results, 'ok': all(result.get('ok', True) for result in results),
            **({'finalized': finalized} if finalized else {}), **({'restart_required': restart} if restart else {})}


def _check_state(receipt, *, accepted):
    value = receipt.get('value')
    value = value if isinstance(value, dict) else {}
    state = receipt.get('state')
    if value.get('transcript_confirmed') is True:
        return 'confirmed'
    if value.get('definite_failure') is True:
        return 'not delivered'
    if value.get('check_error') or value.get('outside_lineage') or (accepted and state in ('error', 'unavailable')):
        return 'could not check'
    if state in ('cancelled', 'error', 'unavailable'):
        return 'not delivered'
    if delivery_waits_for_restart(receipt):
        return 'waiting for restart'
    if accepted or state in ('ok', 'native_queued'):
        return 'accepted without confirmation'
    if state == 'pending':
        return 'pending'
    return 'uncertain'


def _focused(name, held, results, present, waiting=None, by_agent=False):
    """A retry refused, or left part done, because the recipient is focused: `waiting` agents' messages were
    left for after the unfocus while the others were retried."""
    ends = f' {focus.ends(held)}' if held else ''
    reason = f'{name} is focused{ends}, so no steer or follow-up from an agent reaches it; retry after it unfocuses.'
    if present:
        plural = "message" if waiting == 1 else "messages"
        left = ('Not retried' if not waiting else f'{waiting} {plural} not retried, since an agent is retrying'
                if by_agent else f'{waiting} {plural} from agents not retried')
        present(f'{left}: {reason}')
    return {'messages': results, 'ok': False, 'state': 'focused', 'reason': reason, 'focus': held,
            **({'waiting': waiting} if waiting else {})}


def cli_run(root=None, *, json=False, **options):
    result = run(root, **options, _present=None if json else lambda line: print(line, flush=True),
                 _present_error=None if json else lambda line: print(line, file=sys.stderr, flush=True))
    if json:
        return result
    if not result['ok']:
        raise SystemExit(1)


if __name__ == '__main__':
    from ._common import main
    main(configure, run)
