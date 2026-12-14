"""The texts Claude writes for questions and messages to the user (`AskUserQuestion`, `SendUserMessage`,
`PushNotification`), both ways."""
from dataclasses import dataclass
import json

from ..... import normalized_transcript as nt
from ..results import Native, text_of
from ..wording import Wording, first

# --- AskUserQuestion ---

_MORE = 'The user asked for more questions'
_WROTE = '{?response} They also wrote: "{response}".{/response}'
_SKIPPED = '{?skipped} The user skipped {skipped:line}; a skip is not a yes.{/skipped}'
ANSWERED = {
    'timeout': Wording(
        "No response after {seconds:int}s — the user may be away from keyboard. Proceed using your best judgment based on the "
        "context so far; you can re-ask this question later if it's still relevant.{?pieces}\n\nBefore going idle the user had "
        'selected: {pieces}.{/pieces}'),
    'follow_up': Wording(
        _MORE + ' before you proceed. So far they answered: {pieces}.' + _SKIPPED + _WROTE + ' Call AskUserQuestion again with '
        'follow-up questions that build on these answers (do not repeat these); do not start the task yet.'),
    'follow_up_unanswered': Wording(
        _MORE + ' before answering.' + _WROTE + ' Call AskUserQuestion again now with further questions about this decision (do '
        'not repeat these); do not proceed with the task yet.'),
    'plain': Wording(
        'Your questions have been answered: {pieces}. You can now continue with these answers in mind.', {
            '2.1.144': "User has answered your questions: {pieces}. You can now continue with the user's answers in mind."}),
    'careful': Wording(
        'The user answered: {pieces}. Read the answers carefully — they may request clarification, changes, or that you not '
        'proceed — and follow what they actually say.' + _SKIPPED),
    'response': Wording('The user responded: {response}'),
    'unanswered': Wording('The user did not answer the questions.'),
}
_PIECE = Wording('{?answer}"{answer}"{/answer}{?no_answer}(no option selected){/no_answer}'
                 '{?preview} selected preview:\n{preview}{/preview}{?note} notes: {note}{/note}')
NO_PREFERENCE = '[No preference]'


@dataclass(frozen=True)
class QuestionAnswer:
    """The answer to one question. `answer` is the text as Claude has it: the labels picked, or what the person typed."""
    question_index: int
    answer: str | None = None
    selected: tuple = ()  # the option labels the answer names
    free_text: str | None = None  # the answer, when it is not made of labels alone
    note: str | None = None
    selected_preview: str | None = None
    skipped: bool = False


@dataclass(frozen=True)
class Answers:
    """What `AskUserQuestion` answered. A person who turned the questions down rejected the call: see `results`."""
    outcome: str  # 'answered', 'timeout', 'follow_up'
    answers: tuple = ()
    free_response: str | None = None  # what the person wrote in place of the form, or beside it
    afk_timeout_ms: int | None = None
    plain: bool | None = None  # whether Claude's text says only to go on; None lets the writer decide
    edition: str | None = None


def parse_answers(call_input, native):
    """The text alone is enough: a row copied by a compaction has no `toolUseResult`."""
    if native.is_error or native.text is None or (found := first(ANSWERED, native.text)) is None:
        return None
    form, fields = found
    questions = [each for each in call_input.get('questions') or () if isinstance(each, dict)]
    answers = []
    if fields.get('pieces') is not None and (answers := _split(fields['pieces'], questions)) is None:
        return None
    skipped = _skipped(fields.get('skipped'), len(questions))
    if skipped is None:
        return None
    answers = {each.question_index: each for each in answers}
    for index in skipped:
        told = answers.get(index, QuestionAnswer(index))
        answers[index] = QuestionAnswer(index, note=told.note, skipped=True)
    outcome = form if form == 'timeout' else 'follow_up' if form.startswith('follow_up') else 'answered'
    seconds = fields.get('seconds')
    record = Answers(outcome, tuple(answers[index] for index in sorted(answers)), fields.get('response'),
                     None if seconds is None else seconds * 1000, {'plain': True, 'careful': False}.get(form),
                     fields.get('edition'))
    if isinstance(native.structured, dict) and not _agrees(record, questions, native.structured):
        return None
    return record if render_answers(call_input, record).text == native.text else None


def _agrees(record, questions, known):
    """Whether the last thing read is no more than Claude's own record of it. A preview and a typed reply can hold anything,
    so a text of Claude's in other words after one would pass for a part of it."""
    if record.outcome == 'follow_up' and (record.free_response or None) != (known.get('response') or None):
        return False
    notes = known.get('annotations') or {}
    return all(each.selected_preview is None or each.selected_preview == (notes.get(
        questions[each.question_index].get('question')) or {}).get('preview') for each in record.answers)


def _split(text, questions):
    """The answers in a joined text. Each begins with its question, so the next question's text ends it."""
    starts = []
    for index, question in enumerate(questions):
        head = f'"{question.get("question")}"='
        if not starts and text.startswith(head):
            starts.append((index, 0, len(head)))
        elif starts and (at := text.find(', ' + head, starts[-1][2])) >= 0:
            starts.append((index, at + 2, at + 2 + len(head)))
    if not starts:
        return None
    answers = []
    for (index, _, begin), following in zip(starts, [*(start - 2 for _, start, _ in starts[1:]), len(text)]):
        if (fields := _PIECE.parse(text[begin:following])) is None or (fields['answer'] is None) != fields['no_answer']:
            return None
        answers.append(answer_to(questions[index], index, fields['answer'], fields['note'], fields['preview']))
    return answers


def answer_to(question, index, answer, note=None, preview=None):
    """The answer `answer` to a question: which options it names, or else what the person typed."""
    labels = {option.get('label') for option in question.get('options') or () if isinstance(option, dict)}
    picked = () if answer is None else (answer,) if answer in labels else tuple(split_labels(answer) or ()) if question.get(
        'multiSelect') else ()
    named = bool(picked) and all(label in labels for label in picked)
    return QuestionAnswer(index, answer, picked if named else (), None if named else answer, note, preview)


def split_labels(answer):
    """The labels in a multi-select answer, or None. Claude joins them with `, ` and writes one that holds a comma or a
    quote as a JSON string."""
    labels, rest = [], answer
    while True:
        if rest.startswith('"'):
            try:
                label, end = json.JSONDecoder().raw_decode(rest)
            except ValueError:
                return None
        else:
            end = at if (at := rest.find(', ')) >= 0 else len(rest)
            label = rest[:end]
            if '"' in label:
                return None
        labels.append(label)
        if end == len(rest):
            return labels
        if not rest.startswith(', ', end):
            return None
        rest = rest[end + 2:]


def join_labels(labels):
    return ', '.join(json.dumps(label, ensure_ascii=False) if ', ' in label or '"' in label else label for label in labels)


def _skipped(text, count):
    """The questions a text such as `question 1, question 3` names, counted from 0, or None when it names none."""
    if text is None:
        return ()
    numbers = [part.removeprefix('question ') for part in text.split(', ')]
    if not all(number.isdigit() and 0 < int(number) <= count for number in numbers):
        return None
    return tuple(int(number) - 1 for number in numbers)


def render_answers(call_input, record):
    questions = list(call_input.get('questions') or ())
    pieces = []
    for each in record.answers:
        answer = None if each.skipped else _answer(each)
        if answer is None and each.note is None:
            continue
        pieces.append(f'"{questions[each.question_index].get("question")}"=' + _PIECE.render(
            answer=answer, no_answer=answer is None, note=each.note,
            preview=None if each.skipped else each.selected_preview))
    joined = ', '.join(pieces) or None
    skips = ', '.join(f'question {each.question_index + 1}' for each in record.answers if each.skipped) or None
    if record.outcome == 'timeout':
        text = ANSWERED['timeout'].render(seconds=record.afk_timeout_ms // 1000, pieces=joined)
    elif record.outcome == 'follow_up' and joined is None:
        text = ANSWERED['follow_up_unanswered'].render(response=record.free_response)
    elif record.outcome == 'follow_up':
        text = ANSWERED['follow_up'].render(pieces=joined, skipped=skips, response=record.free_response)
    elif record.free_response is not None:
        text = ANSWERED['response'].render(response=record.free_response)
    elif joined is None:
        text = ANSWERED['unanswered'].render()
    elif record.plain if record.plain is not None else _is_plain(record.answers):
        text = ANSWERED['plain'].render(record.edition, pieces=joined)
    else:
        text = ANSWERED['careful'].render(pieces=joined, skipped=skips)
    return Native(text, structured=_structured(questions, record))


def _is_plain(answers):
    """Whether every answer is one of the options offered, so that Claude says only to go on."""
    return all(each.free_text is None and each.note is None and not each.skipped for each in answers)


def _answer(each):
    return each.answer if each.answer is not None else join_labels(each.selected) if each.selected else each.free_text


def _structured(questions, record):
    answers, notes = {}, {}
    for each in record.answers:
        question = questions[each.question_index].get('question')
        if each.skipped or (answer := _answer(each)) is not None:
            answers[question] = NO_PREFERENCE if each.skipped else answer
        more = {key: value for key, value in (('preview', each.selected_preview), ('notes', each.note),
                                              ('unanswered', 'skipped' if each.skipped else None)) if value is not None}
        if more:
            notes[question] = more
    structured = {'questions': questions, 'answers': answers}
    for key, value in (('annotations', notes or None), ('response', record.free_response),
                       ('afkTimeoutMs', record.afk_timeout_ms), ('followUp', record.outcome == 'follow_up' or None)):
        if value is not None:
            structured[key] = value
    return structured


# --- SendUserMessage ---

DELIVERED = Wording('Message delivered to user.{?more}{more}{/more}')


@dataclass(frozen=True)
class Delivered:
    sent_at: object = None
    more: str | None = None  # what Claude says about attachments


def parse_message(call_input, native):
    if native.is_error or native.text is None or (fields := DELIVERED.parse(native.text)) is None:
        return None
    if fields['more'] and not fields['more'].startswith((' (', '\n')):
        return None
    known = native.structured if isinstance(native.structured, dict) else {}
    return Delivered(known.get('sentAt'), fields['more'] or None)


def render_message(call_input, record):
    structured = {'message': call_input.get('message', '')}
    if record.sent_at is not None:
        structured['sentAt'] = record.sent_at
    return Native(DELIVERED.render(more=record.more), structured=structured)


# --- PushNotification ---

_HERE = 'Terminal notification sent.'
NOTIFIED = {  # what Claude says -> (the terminal was notified, the phone was asked to, Claude's `disabledReason`)
    f'{_HERE} Mobile push requested.': (True, True, None),
    'Mobile push requested.': (False, True, None),
    f'{_HERE} Mobile push not sent (Remote Control inactive).': (True, False, 'no_transport'),
    'Mobile push not sent (Remote Control inactive).': (False, False, 'no_transport'),
    'Push not sent — mobile push is disabled in /config.': (False, False, 'config_off'),
    'Not sent — this terminal is active, so your output here already reaches the user; a separate notification would be '
    'redundant.': (False, False, 'user_present'),
}


@dataclass(frozen=True)
class Notified:
    outcome: str  # 'sent', 'not_sent'
    local_sent: bool
    push_sent: bool
    not_sent_reason: str | None = None
    sent_at: object = None


def parse_notified(call_input, native):
    if native.is_error or native.text not in NOTIFIED:
        return None
    local, push, reason = NOTIFIED[native.text]
    known = native.structured if isinstance(native.structured, dict) else {}
    local = known.get('localSent', local) if reason == 'config_off' else local
    return Notified('sent' if local or push else 'not_sent', local, push, reason, known.get('sentAt'))


def render_notified(call_input, record):
    reason = record.not_sent_reason
    local = record.local_sent and reason not in ('config_off', 'user_present')
    if reason not in {each[2] for each in NOTIFIED.values()} or (reason is None and not record.push_sent):
        reason = 'no_transport'  # another harness's reason, which Claude has no words for
    text = next(text for text, said in NOTIFIED.items() if said == (local, record.push_sent and reason is None, reason))
    structured = {'message': call_input.get('message', ''), 'pushSent': record.push_sent, 'localSent': record.local_sent}
    if record.not_sent_reason is not None:
        structured['disabledReason'] = record.not_sent_reason
    if record.sent_at is not None:
        structured['sentAt'] = record.sent_at
    return Native(text, structured=structured)


RESULTS = {'AskUserQuestion': (parse_answers, render_answers), 'SendUserMessage': (parse_message, render_message),
           'PushNotification': (parse_notified, render_notified)}


# --- The same as normalized calls and results ---

def _question_args(given, ctx):
    return nt.AskQuestionArgs(questions=tuple(nt.QuestionItem(
        question=each['question'], header=each.get('header'), multi_select=each.get('multiSelect'),
        options=tuple(nt.QuestionOption(label=option['label'], description=option.get('description'),
                                        preview=option.get('preview')) for option in each['options']))
        for each in given['questions']))


def _question_call(args, ctx):
    """Claude wants a header on every question and a description on every option."""
    questions = []
    for number, each in enumerate(args.questions, 1):
        for name in ('id', 'kind', 'description', 'is_secret'):
            if getattr(each, name):
                ctx.lost('ask_question', name)
        questions.append({'question': each.question, 'header': each.header or f'Q{number}', 'multiSelect': bool(each.multi_select),
                          'options': [{'label': option.label, 'description': option.description or '',
                                       **({} if option.preview is None else {'preview': option.preview})}
                                      for option in each.options]})
    return 'AskUserQuestion', {'questions': questions}


def _answers_out(args, record, ctx):
    return nt.AskQuestionDetail(
        outcome=record.outcome, free_response=record.free_response, afk_timeout_ms=record.afk_timeout_ms,
        answers=tuple(nt.QuestionAnswer(
            question_index=each.question_index, selected=each.selected, free_text=each.free_text, note=each.note,
            skipped=each.skipped or None, selected_preview=each.selected_preview) for each in record.answers)), ()


def _answers_back(args, detail, parts, ctx):
    answers = []
    for position, each in enumerate(detail.answers):
        index = each.question_index if each.question_index is not None else next(
            (number for number, question in enumerate(args.questions) if question.id and question.id == each.question_id), position)
        if index >= len(args.questions):
            ctx.lost('ask_question', 'answers')
            continue
        several = args.questions[index].multi_select or len(each.selected) > 1
        picked = [join_labels(each.selected) if several else each.selected[0]] if each.selected else []
        picked += [each.free_text] if each.free_text is not None else []
        answers.append(QuestionAnswer(index, ', '.join(picked) if picked else None, each.selected, each.free_text, each.note,
                                      each.selected_preview, bool(each.skipped)))
    answers.sort(key=lambda each: each.question_index)  # Claude's text names them in the order of the questions
    outcome = detail.outcome
    if outcome == 'timeout' and detail.afk_timeout_ms is None:  # Claude's text names the seconds
        outcome = 'answered'
        ctx.lost('ask_question', 'outcome')
    if detail.outcome == 'answered' and not answers and detail.free_response is None and ctx.harness != 'claude':
        raise ValueError('the answers are not known')  # Claude's text would say that nobody answered
    plain = None if outcome != 'answered' or detail.free_response is not None or not any(
        each.answer is not None or each.note is not None for each in answers) else _is_plain(answers)
    return Answers(outcome, tuple(answers), detail.free_response, detail.afk_timeout_ms, plain)


def _message_out(args, record, ctx):
    parts = () if record.more is None else (nt.TextPart(text=record.more),)
    return nt.MessageUserDetail(outcome='delivered', sent_at=record.sent_at), parts


def _notify_call(args, ctx):
    return 'PushNotification', {'message': args.message, **({'status': 'proactive'} if args.proactive else {})}


def _notified_back(args, detail, parts, ctx):
    record = Notified(detail.outcome, bool(detail.local_sent), bool(detail.push_sent), detail.not_sent_reason, detail.sent_at)
    known = record.local_sent or record.push_sent if record.outcome == 'sent' else record.not_sent_reason in {
        reason for _, _, reason in NOTIFIED.values() if reason is not None}
    if not known:
        raise ValueError("it isn't known what was sent, or why nothing was")
    return record


def _notified_out(args, record, ctx):
    return nt.NotifyUserDetail(outcome=record.outcome, local_sent=record.local_sent, push_sent=record.push_sent,
                               not_sent_reason=record.not_sent_reason, sent_at=record.sent_at), ()


ARGS = {
    'AskUserQuestion': _question_args, 'SendUserMessage': lambda given, ctx: nt.MessageUserArgs(message=given['message']),
    'PushNotification': lambda given, ctx: nt.NotifyUserArgs(
        message=given['message'], proactive=True if given.get('status') == 'proactive' else None),
}
CALLS = {'ask_question': _question_call, 'message_user': lambda args, ctx: ('SendUserMessage', {'message': args.message}),
         'notify_user': _notify_call}
DETAILS = {
    'ask_question': (_answers_out, _answers_back),
    'message_user': (_message_out, lambda args, detail, parts, ctx: Delivered(detail.sent_at, text_of(parts))),
    'notify_user': (_notified_out, _notified_back),
}
