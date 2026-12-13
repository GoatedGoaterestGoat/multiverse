"""Human summaries of delivery evidence; internal receipts stay unchanged."""
import re
import json
from ..display import clean, paused_queue_cause
from ._common import delivery_waits_for_restart


def inbox_reminder(name):
    return f'Reminder: you have unread inbox messages from {clean(name)}. Read them with mv2 inbox.'


def queued_note(directory, command):
    """What an agent's own `mv2 inbox` or `mv2 held` adds when mv2 knows its harness holds follow-ups for it, else None.

    The read can take up to 2 s, so call it with no lock held. It marks nothing read and never fails the command.
    """
    from ..runtime import queued_prompts
    from ..runtime.agent_identity import sender_actor
    try:
        caller = sender_actor(acting='check queued follow-ups')
        if caller is None or caller.directory.resolve() != directory.resolve():
            return None
        count, _, _ = queued_prompts.follow_ups(directory.parents[2], directory.name)
    except Exception:
        return None
    return (f'You have follow-up messages queued for you. They are not shown in mv2 {command}. '
            'End your current turn to receive them.') if count else None


def delivery_advice_state(directory, *, root=None):
    """Observe a live agent, an unavailable wake, and a failed launch still finishing."""
    from ..runtime import native
    from ..store import read, retry_missing
    from ..universe import agents
    try:
        properties = retry_missing(lambda: read(directory / 'properties.json'))
        facts = agents.runtime(directory)
        live = native.observe(properties, facts)['live']
        cannot_wake = (root is not None and live in ('stopped', 'dormant')
                       and native.wake_unavailable(root, directory, properties, facts))
        running = live == 'alive'
        return running, cannot_wake, running and facts.get('state') == 'failed'
    except (OSError, ValueError, KeyError, RuntimeError):
        return False, False, False


def failure_reason(reason, text='', *, preserve_details=False, launch_only=False):
    reason = str(reason or 'the session could not accept the message')
    if text:
        # Replace whole reflected values once. Short conversational tokens are
        # not secrets and occur inside ordinary diagnostic prose.
        pieces = {text, json.dumps(text, ensure_ascii=False)[1:-1], *text.splitlines()}
        pieces = {piece for piece in pieces if len(piece.strip()) >= 7 or (len(piece.strip()) >= 3 and any(char.isspace() for char in piece.strip()))}
        if pieces:
            pattern = r'(?<!\w)(?:' + '|'.join(re.escape(piece) for piece in sorted(pieces, key=len, reverse=True)) + r')(?!\w)'
            reason = re.sub(pattern, 'the message', reason)
    if preserve_details:
        # Wake refusals carry actionable record paths and recovery instructions.
        # Keep them whole; the summary supplies the final sentence separator.
        return clean(reason).removesuffix('.')
    lower = reason.lower()
    if 'cannot wake' in lower:
        return 'this harness cannot resume with a message'
    if 'different' in lower and ('session' in lower or 'thread' in lower):
        return 'the saved conversation does not match the running session'
    if 'not registered' in lower or 'inbox key' in lower:
        return 'messaging is not connected for this session'
    if 'not controllable' in lower or 'direct input' in lower:
        return 'the conversation is not ready to receive messages'
    if 'plain' in lower or 'bridge mode' in lower:
        return 'this running session does not support messaging'
    if 'binding' in lower or 'bound' in lower:
        return 'this launch does not support messaging' if launch_only else 'the session is still starting'
    # Keep UUID path components intact while summarizing opaque transport identifiers.
    reason = re.sub(r'(?<!/)\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b(?!/|\.\w)', 'the session', reason, flags=re.I)
    reason = re.sub(r'\b(?:thread|turn|msg|message|launch)[_-][a-zA-Z0-9_-]{6,}\b', 'the session', reason)
    reason = reason.splitlines()[0].split(';')[0].strip().rstrip('.')
    reason = ' '.join(reason.split())
    for original, replacement in (('Pre-submission session check failed:', 'session check failed:'),
                                   ('Native', 'Session'), ('native', 'session'),
                                   ('RPC', 'connection'), ('transcript', 'conversation')):
        reason = reason.replace(original, replacement)
    return (reason[:220].rstrip() + '…' if len(reason) > 220 else reason) or 'the session could not accept the message'


def _delivery_line(name, receipt, *, delivery='steer', wake=False, check=False, retry=False,
                   accepted=False, text='', running=False, restart_reported=False, failed_inbox=None,
                   cannot_wake=False, finishing=False):
    state = receipt.get('state')
    value = receipt.get('value')
    value = value if isinstance(value, dict) else {}
    reason = str(receipt.get('reason') or '')
    dismiss = (f' To stop checking it, use mv2 deliver {name} --dismiss; it may still have arrived.' if check else '')
    if state == 'read':
        return f'{name}: message already read in the inbox' + (', not resent.' if retry else '.')
    if check and delivery_waits_for_restart(receipt):
        return f'{name}: message waiting for restart.'
    if value.get('dismissed') is True:
        return f'{name}: message dismissed; kept in history. Nothing resent.'
    resend = '' if failed_inbox else ' Send a new message if you still want it delivered.'
    if value.get('outside_lineage') is True:
        if value.get('retired_by_fresh_start') is True:
            return (f'{name}: message {json.dumps(clean(text), ensure_ascii=False)} never reached the new conversation. '
                    'Send a new message if you still want it delivered.')
        if value.get('final') is True or retry:
            advice = ('.' if failed_inbox else ', then send a new message if you still want it delivered.')
            return (f'{name}: cannot retry saved message {json.dumps(clean(text), ensure_ascii=False)}: '
                    'its conversation is outside the recorded lineage. Verify the original conversation' + advice)
        return (f'{name}: cannot check message {json.dumps(clean(text), ensure_ascii=False)}: '
                'its conversation is outside the recorded lineage. Inspect the original conversation. Do not resend without verifying it.')
    if state == 'cancelled' and value.get('lost_when_stopped') is True:
        return (f'{name}: message {json.dumps(clean(text), ensure_ascii=False)} not delivered: lost when the agent stopped. '
                'If the harness restored a draft, it has not been submitted.') + resend
    if state == 'cancelled':
        return f'{name}: message cancelled before delivery.' + resend
    if value.get('paused') is True:
        cause = paused_queue_cause(value.get('paused_reason', 'interrupt'))
        suffix = f' {cause}' if cause else ''
        return f'{name}: message queued and paused{suffix}. A new submitted message or terminal turn resumes the queue. Do not resend.'
    if state in ('error', 'unavailable'):
        refused = value.get('wake_refused') is True or value.get('definite_failure') is True
        if value.get('repair_terminal') is True:
            why = failure_reason(reason, text, preserve_details=True)
            action = 'check' if check and not refused else 'retry'
            prefix = f'Not delivered to {name}'
            if check:
                prefix = f'{name}: message not delivered' if refused else f'{name}: could not check delivery'
            if value.get('wake_refused') is True and not check:
                advice = ('' if failed_inbox else
                          ' For a launch-only agent, resend with --delivery inbox-only for manual reading.')
                return (f'{prefix}: {why}. Saved; resolve the named terminal problem. '
                        f'With a working bridge, run mv2 deliver {name} --retry.' + advice)
            return (f'{prefix}: {why}. Saved; resolve the named terminal problem, '
                    f'then mv2 deliver {name} --{action}.')
        if value.get('repair_journal'):
            return (f'{name}: could not {"check delivery" if check else "retry saved message"}: {clean(reason)}. '
                    f'Saved; after repairing the journal, run mv2 deliver {name} --{"check" if check else "retry"}.')
        # A file path is actionable evidence, not an opaque native identifier.
        why = (clean(reason) if value.get('pre_submission_failure') is True else
               failure_reason(reason, text, preserve_details=value.get('wake_refused') is True or value.get('check_error') is True,
                              launch_only=value.get('launch_only') is True))
        if value.get('read_inbox') is True:
            return f'Not delivered to {name}: {why}.'
        if value.get('launch_only') is True and value.get('final') is False:
            return (f"Not delivered to {name}: {why}. Saved; fix the reason and resume with a working bridge, "
                    f"then mv2 deliver {name} --retry or --dismiss.")
        if value.get('launch_only') is True:
            return (f"Not delivered to {name}: {why}. Saved; resend it with --delivery inbox-only "
                    f"for manual reading, or attach with mv2 attach {name}.")
        if value.get('pre_submission_failure') is True:
            return (f"Not delivered to {name}: {why}. Saved without submission; repair the named file, "
                    f"then mv2 deliver {name} --retry or --dismiss.")
        if value.get('repair_runtime'):
            return (f"Not delivered to {name}: {why}. Saved; restore {clean(value['repair_runtime'])}, "
                    f"or run mv2 kill {name} to close its verified terminal, then mv2 deliver {name} --retry or --dismiss.")
        if refused:
            if check:
                if cannot_wake:
                    action = (f'Have {name} run mv2 inbox.' if failed_inbox == 'waiting' else
                              f'This harness cannot wake the agent with a message. Run mv2 deliver {name} --dismiss.')
                elif restart_reported:
                    action = f'After the restart, run mv2 deliver {name} --retry.'
                elif value.get('retirement_refused') is True:
                    action = f'Run mv2 deliver {name} --retry or --dismiss.'
                else:
                    action = f'Fix the reason, then run mv2 deliver {name} --retry or --dismiss.'
                return f'{name}: message not delivered: {why}. {action}'
            return (f"Not delivered to {name}: {why}. Saved; fix the reason, "
                    f"then mv2 deliver {name} --retry or --dismiss.")
        if check:
            if restart_reported:
                return f'{name}: could not check delivery: {why}. After the restart, run mv2 deliver {name} --check.'
            if running:
                return (f'{name}: could not check delivery: {why}. Saved. Restart it with mv2 kill {name}, '
                        f'then mv2 resume {name}. Then run mv2 deliver {name} --check.')
            return f"{name}: could not check delivery: {why}. Saved; resume it, then mv2 deliver {name} --check."
        if finishing:
            return (f'Not delivered to {name}: the previous launch failed and is still finishing. '
                    f'Saved. Retry shortly with mv2 deliver {name} --retry. '
                    f'If it does not finish, run mv2 kill {name}.')
        if running:
            return (f"Not delivered to {name}: {why}. Saved; restart it with mv2 kill {name}, "
                    f"then mv2 resume {name}, then mv2 deliver {name} --retry or --dismiss.")
        return f"Not delivered to {name}: {why}. Saved; resume it, then mv2 deliver {name} --retry or --dismiss."
    if state == 'unknown':
        if value.get('recheck_unavailable') is True:
            return f"{name}: cannot tell whether it received the message. {clean(reason).rstrip('.')}. Do not resend." + dismiss
        if accepted and value.get('evidence_problem'):
            return (f"{name}: message accepted; cannot yet tell whether it arrived. {clean(value['evidence_problem']).rstrip('.')}; "
                    f"then run mv2 deliver {name} --check. Do not resend.") + dismiss
        if accepted:
            return f'{name}: message accepted; no confirmation yet. Do not resend.' + dismiss
        if value.get('evidence_problem'):
            return (f"{name}: cannot yet tell whether it received the message. {clean(value['evidence_problem']).rstrip('.')}; "
                    f"then run mv2 deliver {name} --check. Do not resend.") + dismiss
        return f"{name}: cannot yet tell whether it received the message. Saved; run mv2 deliver {name} --check before sending again." + dismiss
    if value.get('transcript_confirmed') is True:
        return f'{name}: message confirmed in its conversation.'
    if wake or 'interactive starting prompt' in reason or 'interactive prompt' in reason:
        return f'{name} was stopped; resuming it with your message.'
    if state == 'pending':
        return f'{name} is starting; your message will be delivered when ready.'
    if check:
        if 'queue' in reason.lower():
            return f'{name}: message is queued for its next turn. Do not resend.'
        return f'{name}: message accepted; no confirmation yet. Do not resend.' + dismiss
    if value.get('idle_start_error'):
        return f'{name} has your message queued; its next turn has not started. Run mv2 deliver {name} --check; do not resend.'
    if value.get('queued_submission_id') and not value.get('turn_id'):
        return f'{name} has your message queued for its next turn.'
    if 'idle queue' in reason:
        return f'{name} started a turn with your message.'
    if receipt.get('mode', delivery) == 'follow-up':
        return f'{name} has your message for its next turn.'
    return f'Sent to {name}; it reads this at its next pause.'


def delivery_line(name, receipt, *, failed_inbox=None, cannot_wake=False, **kwargs):
    if failed_inbox == 'read' and receipt.get('state') in ('error', 'unavailable'):
        return f'{name}: message already read in the inbox.'
    line = _delivery_line(name, receipt, failed_inbox=failed_inbox, cannot_wake=cannot_wake, **kwargs)
    value = receipt.get('value') or {}
    if failed_inbox == 'waiting':
        line += f" It is waiting in {name}'s inbox."
        if (not cannot_wake and receipt.get('state') in ('error', 'unavailable')
                and not any(value.get(key) for key in
                            ('dismissed', 'outside_lineage', 'check_error', 'repair_journal', 'read_inbox'))):
            line += ' A retry submits it as a prompt if it is still unread.'
    elif failed_inbox == 'read':
        line += f' {name} already read it in the inbox.'
    if value.get('historical_conversation') is True and value.get('native_session_id'):
        if value.get('paused') is True:
            return (f'{name}: message queued and paused in original conversation {value["native_session_id"]}. '
                    'Return to that conversation before submitting new input. Do not resend.')
        line += f" Original conversation: {clean(value['native_session_id'])}."
    if value.get('navigation_wait'):
        return f"{name}: saved until the conversation switch resolves; it has not been submitted."
    return line
