"""The normalized entries for what Claude stores as a text of its own (`entries`), and Claude's text for each.

Each kind has a pair. The reading half gives the entry and `values`: what Claude's text says that the entry has no
field for. The writing half gives the text back from both, and Claude's current wording when there are no values, as for
an entry from another harness.
"""
import re

from .... import normalized_transcript as nt
from . import entries, media

MARKER = re.compile(r'\[Image #(\d+)\]')  # where in a prompt's text a pasted image belongs
TOLD = 'The text of this message could not be read from the other harness.'


# --- Prompts ---

def read_prompt(content, ids=None):
    """A prompt's parts, with each pasted image where its marker stands, and `how` to put them back: the markers' numbers. `ids`:
    the numbers the row lists, one for each image. A marker without an image is text the person typed, and an image without a
    marker, or another file, comes after the text. Where the numbers don't tell which image is which, all stays as it is and
    `how` is None."""
    parts = media.to_parts(content)
    if len(parts) < 2 or parts[0].kind != 'text' or any(each.kind == 'text' for each in parts[1:]):
        return parts, None
    said, *pieces = MARKER.split(parts[0].text)
    files, images = parts[1:], [place for place, each in enumerate(parts[1:]) if each.kind == 'image']
    known = list(map(str, ids)) if isinstance(ids, list) and len(ids) == len(images) else pieces[::2]
    if len(known) != len(images) or len(set(known)) != len(known):
        return parts, None
    where, mixed, numbers, order = dict(zip(known, images)), [], [], []
    for number, after in zip(pieces[::2], pieces[1::2]):
        if (place := where.pop(number, None)) is None:
            said += f'[Image #{number}]{after}'
            continue
        mixed += nt.TextPart(text=said), files[place]
        numbers.append(int(number))
        order.append(place)
        said = after
    order += [place for place in range(len(files)) if place not in order]
    mixed += nt.TextPart(text=said), *(files[place] for place in order[len(numbers):])
    how = None if not numbers else numbers if order == list(range(len(numbers))) else {'numbers': numbers, 'order': order}
    return tuple(each for each in mixed if each != nt.TextPart(text='')), how


def write_prompt(parts, how, ctx):
    """`(content, numbers)`: one text with a marker for each image, then the images. `how`: what `read_prompt` gave, and with
    None the parts are written as they are."""
    blocks = media.to_blocks(parts, ctx)
    numbers, order = (how['numbers'], how['order']) if isinstance(how, dict) else (how, None)
    files = [block for block in blocks if block['type'] != 'text']
    if order is not None and len(order) == len(files):
        marks = iter([*(f'[Image #{number}]' for number in numbers), *[''] * len(files)])  # the rest came after the text
        text = ''.join(block['text'] if block['type'] == 'text' else next(marks) for block in blocks)
        return [{'type': 'text', 'text': text}, *(files[order.index(place)] for place in range(len(files)))], numbers
    if numbers is None or not files or any(block['type'] != 'image' for block in files):
        return media.joined(blocks), None
    if len(numbers) != len(files):
        numbers = list(range(1, len(files) + 1))
    text, before, left = '', None, iter(numbers)
    for block in blocks:
        if block['type'] == 'text':
            text += ('\n\n' if before == 'text' else '') + block['text']
        else:
            text += f'[Image #{next(left)}]'
        before = block['type']
    return [{'type': 'text', 'text': text}, *files], numbers


# --- Notices of background work ---

def read_notice(text, started):
    """The entry of a task notification, or None when the text isn't one of Claude's."""
    if (notice := entries.parse_notice(text)) is None:
        return None
    values, usage = dict(notice.values), dict(notice.usage or {})
    path, branch = notice.workspace or (None, None)
    said = {'note': notice.note, 'branch': branch, 'agents': usage.pop('agents', None)}
    values |= {name: value for name, value in said.items() if value is not None}
    if notice.content == '':
        values['empty'] = True
    return nt.TaskNotice(
        task_id=notice.task_id, started_by=notice.started_by, task_kind=notice.task_kind, status=notice.status,
        summary=notice.summary, content=media.to_parts(notice.content), usage=nt.TaskUsage(**usage) if usage else None,
        output_path=notice.output_path, workspace=path, started_turn=started), values


def write_notice(body, values, ctx):
    values, own, usage = dict(values), ctx.harness == 'claude', None
    note, branch, agents, empty = (values.pop(name, None) for name in ('note', 'branch', 'agents', 'empty'))
    if body.usage is not None:
        counts = {name: getattr(body.usage, name) for name in ('tokens', 'tool_uses', 'duration_ms')}
        if None in counts.values():  # Claude's line has all three
            ctx.lost('task_notice', 'usage')
        else:
            usage = {'agents': agents, **{name: int(count) for name, count in counts.items()}}
    title, summary = None, body.summary
    if not own:  # Claude and mv2 know a notice only by Claude's sentence, so the other harness's summary is its title
        task = ctx.tasks.get(body.task_id)
        title, summary = task and task.title or body.summary, None
        unnamed = body.status == 'unfinished_at_restart' and body.task_kind != 'agent'  # Claude's sentence names no task
        if body.summary and (title != body.summary or unnamed):
            ctx.lost('task_notice', 'summary')
    content = media.to_content(body.content, ctx)
    if isinstance(content, list):
        content = '\n'.join(media.to_texts(body.content, ctx, 'a notice'))
    return entries.render_notice(entries.TaskNotice(
        body.task_id or 'unknown', body.status or 'completed', body.task_kind, title, summary=summary,
        content=content if content or empty else None, started_by=body.started_by, output_path=body.output_path,
        usage=usage, workspace=None if body.workspace is None else (body.workspace, branch), note=note, values=values))


# --- Messages of other agents ---

def read_message(text, origin, started):
    """The entry of a message from another agent. Where Claude stored the text alone, the origin names the sender."""
    coordinator = origin.get('kind') == 'coordinator'
    message = entries.parse_message(text) or entries.AgentMessage(
        text, 'coordinator' if coordinator else 'other_session', values={'plain': True})
    values = {**message.values, **({'report': True} if message.is_report else {})}
    sender = message.sender
    if sender is None and isinstance(origin.get('from'), str):
        sender, values['unnamed'] = origin['from'], True
    return nt.AgentMessage(sender=sender, relation=message.relation, content=media.to_parts(message.content),
                           summary=message.summary, started_turn=started), values


def write_message(body, values, ctx):
    values = dict(values)
    content = '\n'.join(media.to_texts(body.content, ctx, "an agent's message"))
    if body.opaque is not None and not content:
        ctx.lost('agent_message', 'text only the other harness can read')
        content = TOLD
    if ctx.harness != 'claude':
        for name in ('recipient', 'priority', *(('summary',) if body.relation != 'teammate' else ())):
            if getattr(body, name) is not None:
                ctx.lost('agent_message', name)
    if values.pop('plain', False):
        return content
    sender, report = None if values.pop('unnamed', False) else body.sender, values.pop('report', False)
    relation = body.relation or 'subagent'  # another harness can leave it out, and only an envelope names the sender
    return entries.render_message(
        entries.AgentMessage(content, relation, sender, body.summary, report, values),
        started_turn=body.started_turn is True and ctx.harness != 'claude')


# --- Notes from the harness to the model ---

def read_reminder(text):
    """`(text, wrapped)`: a note without Claude's tag around it. `wrapped` is None where it had none, and True where a
    line break followed the tag."""
    fields = entries.REMINDER.parse(text)
    return (text, None) if fields is None else (fields['text'], bool(fields['newline']))


def write_reminder(text, wrapped):
    return text if wrapped is None else f'<system-reminder>\n{text}\n</system-reminder>' + '\n' * wrapped
