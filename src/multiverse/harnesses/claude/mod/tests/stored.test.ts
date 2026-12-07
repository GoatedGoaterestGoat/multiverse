// Offline tests of the stored-rows reports the mod sends for core's turn events (hooks/stored.ts, with index.ts's
// reports): `claude plugin test`. Core derives the events; these check only the boundaries, the covered row and the
// attempts. The test's hooks stand in for Claude's core and the host: the status reports, with the reports each
// carries, and the transcript file, as the row ids the mod finds (the test decides when a row lands there).
import type { On } from 'claude-code'
import { describe, expect, mock, test } from './kit'
import * as stored from '../hooks/stored'

const STEER = '3f2a0c1e-1111-4222-8333-944455556661'
const RUN = '7a1b2c3d-1111-4222-8333-944455556671'  // an 'mv2 slash' run: its slash record's id
type Report = { status: string; turns: Record<string, unknown>[]; at: number; session: string | null }

// `slow`: each read of the transcript file takes all the time it is allowed. `heldInfo`: Claude never answers
// $.session.info().
// Each test's plugin is a fresh copy, but the one before it can still be finishing a report as the next test starts,
// and that call reaches the next test's hooks. Each world names its own Python, so it counts only its own copy's.
let worlds = 0

function world(on: On, env: Record<string, string> = {}, slow = false, heldInfo = false) {
  const python = `/python-${++worlds}`
  mock.env(on, { MV2_PYTHON: python, MV2_AGENT_DIR: '/agent', MV2_LAUNCH_ID: 'launch-1', ...env })
  const clock = mock.clock(on, { now: 0 })
  on('session.version', async () => ({ value: { version: '2.1.337' } }))  // steers go in with wait: false
  // Claude's own part of session.start and turn.complete; `heldHooks`, when set, holds it (the mod's hook resumes later).
  const heldHooks: { start?: Promise<void>; complete?: Promise<void>; compact?: Promise<void> } = {}
  on('session.start', async ($, e) => { if (heldHooks.start !== undefined) await heldHooks.start; return { cwd: e.cwd } })
  on('turn.start', async ($, e) => ({ turnId: e.turnId }))
  on('turn.complete', async ($, e) => { if (heldHooks.complete !== undefined) await heldHooks.complete; return { text: e.answer } })
  on('session.receive', async ($, e) => ({ text: e.text }))
  // Claude's process file, naming its session: after a /clear, a /resume or a fork it names the new one, as Claude's
  // does, unless the test sets `processFile.id` itself (`follows: false`).
  const processFile: { id?: string; follows: boolean } = { follows: true }
  on('classic.SessionEnd', async () => ({}))
  on('classic.SessionStart', async ($, e) => {
    const start = e as unknown as { source?: string; session_id?: string }
    if (['clear', 'resume', 'fork'].includes(start.source ?? '') && processFile.follows) processFile.id = start.session_id
    return {}
  })
  // Claude's own compaction: `compactError.message`, when set, makes it fail with that error.
  const compactError: { message?: string } = {}
  on('session.compact', async () => {
    if (heldHooks.compact !== undefined) await heldHooks.compact
    if (compactError.message !== undefined) throw new Error(compactError.message)
    return { skip: 'test' } as never
  })
  // A row's append the test holds after the row is stored (on disk, its callback not yet returned): hold(uuid).
  const holds = new Map<string, { entered: () => void; until: Promise<void> }>()
  on('session.append', async ($, e, next) => {
    const result = await next(e)
    const held = holds.get(e.uuid)
    if (held !== undefined) { held.entered(); await held.until }
    return result
  })
  on('prompt.submit', async ($, e) => ({ text: e.text, origin: e.origin }))
  // The files the mod writes, by path.
  const written = new Map<string, string>()
  on('fs.write', async ($, e) => { written.set(e.path, e.text); return { value: undefined } })
  // Files the mod reads (the launch's runtime.json, its queue file), by path; any other read finds nothing.
  const known = new Map<string, string>()
  on('fs.read', async ($, e) => {
    const text = known.get(e.path)
    if (text === undefined) throw new Error('no such file')
    return { value: text } as never
  })
  // What a folder listing finds, by folder.
  const listed = new Map<string, { name: string; mtimeMs: number }[]>()
  on('fs.list', async ($, e) => ({ value: (listed.get(e.path) ?? []).map((entry) => ({ ...entry, kind: 'file', size: 1, isLink: false })) }) as never)
  on('fs.stat', async () => { throw new Error('no such file') })
  on('ui.log', async () => ({ value: undefined }))
  // Claude's answer to a session id lookup; `idHeld.until`, when set, holds it.
  const idHeld: { until?: Promise<void> } = {}
  on('session.id', async () => { if (idHeld.until !== undefined) await idHeld.until; return { value: 's1' } })
  // `info.transcriptPath`: what Claude answers for the transcript's path (undefined: it gives none).
  const info: { transcriptPath?: string } = { transcriptPath: '/home/.claude/projects/p/s1.jsonl' }
  on('session.info', async () => {
    if (heldInfo) await new Promise<void>(() => {})
    return { value: { ...info } } as never
  })
  // The commands Claude lists and runs, for a command mv2 asks the mod to run.
  on('command.list', async () => ({ value: [{ name: 'context', description: 'Context usage', source: 'builtin' },
    { name: 'compact', description: 'Compact the conversation', source: 'builtin' }] }) as never)
  on('command.run', async () => ({ text: '' }) as never)
  on('session.messages', async () => ({ value: [] }) as never)
  on('session.model', async () => ({ value: 'claude-haiku-5-5' }) as never)
  on('settings.read', async () => ({ value: {} }) as never)
  const disk: (string | Record<string, unknown>)[] = []  // the whole records in the transcript file, in order (an id stands for a plain row)
  // Another conversation's file, by path, where a test sets one (any other path reads `disk`); `paths`: each path read.
  const files = new Map<string, (string | Record<string, unknown>)[]>()
  const paths: string[] = []
  const after = { text: '' }  // anything after them: a record still being written, say
  const reports: Report[] = []
  const reads: number[] = []  // each read's allowed time
  // A slow read returns once the test has moved the clock past the time it was allowed (release()).
  const held: { until: number; wake: () => void }[] = []
  const release = () => { for (const read of held.splice(0)) if (read.until <= clock.now()) read.wake(); else held.push(read) }
  const ok = (stdout = '') => ({ value: { exitCode: 0, stdout, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } })
  // The move mv2 records after a /clear; `hanging.until`, when set: core answers no status report until it settles.
  const moves: { session: string; previous: string; reason: string; after: number; at: number }[] = []  // `after`: how many reports went before it
  const hanging: { until?: Promise<void> } = {}
  const failing = { reads: 0 }  // the next reads of the transcript that fail
  on('process.run', async ($, e) => {
    if (e.argv[0] === 'sh' && String(e.argv[2] ?? '').includes('/sessions/')) return ok(processFile.id === undefined ? '' : JSON.stringify({ sessionId: processFile.id }))
    if (e.argv[0] === python && e.argv.includes('--native-session-id')) {
      moves.push({ session: e.argv[e.argv.indexOf('--native-session-id') + 1] ?? '', after: reports.length, at: clock.now(),
        previous: e.argv[e.argv.indexOf('--previous-session-id') + 1] ?? '', reason: e.argv[e.argv.indexOf('--session-reason') + 1] ?? '' })
      return ok()
    }
    const at = e.argv[0] === python ? e.argv.indexOf('--status') : -1
    if (at >= 0 && hanging.until !== undefined) await hanging.until
    if (at >= 0) {
      const flag = e.argv.indexOf('--turn-events-json')
      const session = e.argv.indexOf('--turn-session-id')
      reports.push({ status: e.argv[at + 1] ?? '', turns: flag < 0 ? [] : JSON.parse(e.argv[flag + 1] ?? '[]'), at: clock.now(),
        session: session < 0 ? null : e.argv[session + 1] ?? null })
      return ok()
    }
    if (e.argv[0] === 'sh' && e.argv[3] === 'rows' && failing.reads > 0) {
      failing.reads -= 1
      return { value: { exitCode: 1, stdout: '', stderr: 'gone', isStdoutTruncated: false, isStderrTruncated: false } }
    }
    if (e.argv[0] === 'sh' && e.argv[3] === 'rows') {
      const allowed = (e as { init?: { timeoutMs?: number } }).init?.timeoutMs ?? 0
      reads.push(allowed)
      paths.push(e.argv[4] ?? '')
      if (slow) await new Promise<void>((wake) => held.push({ until: clock.now() + allowed, wake }))
      const entries = files.get(e.argv[4] ?? '') ?? disk
      return ok(entries.map((entry) => JSON.stringify(typeof entry === 'string' ? { type: 'user', uuid: entry } : entry) + '\n').join('') + after.text)
    }
    return ok()
  })
  const turns = () => reports.flatMap((r) => r.turns).map(({ since: _, first: __, ...rest }) => rest)
  const chain = () => reports.flatMap((r) => r.turns)
  const stored = () => reports.flatMap((r) => r.turns.map((t): Record<string, unknown> => ({ ...t, session: r.session })))
  const hold = (uuid: string) => {
    let entered = () => {}
    let release = () => {}
    const reached = new Promise<void>((resolve) => { entered = resolve })
    holds.set(uuid, { entered: () => entered(), until: new Promise<void>((resolve) => { release = resolve }) })
    return { reached, release: () => release() }
  }
  return { clock, disk, files, known, written, listed, paths, after, reports, reads, turns, chain, stored, failing, release, hold, idHeld, heldHooks, info, processFile, moves, hanging,
    compactError }
}

type Raise = { session: { append: (input: never) => Promise<unknown> } }
const row = ($: Raise, uuid: string, door: string, origin: Record<string, unknown>, message: Record<string, unknown>) =>
  $.session.append({ uuid, door, origin, message: { role: 'user', content: [{ type: 'text', text: 'x' }], ...message } } as never)
const prompt = ($: Raise, uuid: string, origin: Record<string, unknown> = { kind: 'composer' }) => row($, uuid, 'prompt', origin, { type: 'user' })
const answer = ($: Raise, uuid: string) => row($, uuid, 'response', { kind: 'model' }, { type: 'assistant', role: 'assistant' })
const done = ($: Raise, uuid: string) => row($, uuid, 'notice', { kind: 'engine' }, { type: 'system', name: 'turn_duration' })
const complete = (turnId: string, reason: 'answer' | 'aborted' = 'answer') =>
  ({ turnId, answer: '', durationMs: 1, isAborted: reason === 'aborted', reason })
const P1 = 'a1111111-1111-4111-8111-111111111111'
const R1 = 'a2222222-2222-4222-8222-222222222222'
const D1 = 'a3333333-3333-4333-8333-333333333333'

const P2 = 'a5555555-5555-4555-8555-555555555555'
const J1 = 'b2222222-2222-4222-8222-222222222222'
const FOLLOW = '7a1b2c3d-1111-4222-8333-944455556672'
const mv2Prompt = ($: Raise, uuid: string, text: string) =>
  row($, uuid, 'prompt', { kind: 'plugin', name: 'multiverse', asUser: true }, { type: 'user', content: [{ type: 'text', text }] })
// Claude's queued command for the mod's prompt that entered the running turn (`wait: false`).
const steerRow = ($: Raise, uuid: string, text: string) =>
  row($, uuid, 'delivery', { kind: 'plugin', name: 'multiverse', asUser: true }, { type: 'attachment', name: 'queued_command', isMeta: true,
    content: [{ type: 'text', text: `<system-reminder>\nThe user sent a new message while you were working:\n${text}\n</system-reminder>` }] })
const ended = (turnId: string, reason: string, isAborted = false) => ({ turnId, answer: '', durationMs: 1, isAborted, reason })
type W = ReturnType<typeof world>
const until = async (w: W, done: () => boolean, steps = 40, ms = 100) => {
  for (let i = 0; i < steps && !done(); i++) await w.clock.advance(ms)
}
// The fields a report carries besides its range.
const edge = (fields: Record<string, unknown>) => ({ type: 'stored', ending: null, attempts: {}, ...fields })

describe('stored rows', () => {
  test("a call's start reports the rows stored before it, and its end goes once its last row is on disk, before idle", async ($, on) => {
    // Claude ends a call about 0.1-0.2 s before its rows reach the transcript file: core reads the rows a report
    // covers, so one sent at once would find them missing, and an idle sent before the end breaks 'the end comes first'.
    const w = world(on)
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await answer($, R1)
    await done($, D1)
    await $.turn.complete(complete('t1') as never)
    await until(w, () => false, 4, 50)
    expect(w.turns()).toEqual([edge({ through: P1, starting: true })])
    expect(w.reports.some((r) => r.status === 'idle')).toBe(false)
    w.disk.push(R1, D1)
    await until(w, () => w.reports.some((r) => r.status === 'idle'))
    expect(w.turns()).toEqual([edge({ through: P1, starting: true }), edge({ through: D1, ending: 'finished' })])
    const end = w.reports.findIndex((r) => r.turns.some((t) => t.ending === 'finished'))
    const idle = w.reports.findIndex((r) => r.status === 'idle')
    expect([end >= 0, end <= idle, w.reports.slice(0, end).some((r) => r.status === 'idle')]).toEqual([true, true, false])
  })

  test("inputs queued behind a call are in the next call's starting report with their deliveries, never in the call's end", async ($, on) => {
    // Issue #47's shape: Claude stores each follow-up queued behind a call as its own row right after the call ends,
    // then starts one call for them all. Core makes each row a turn by its delivery; an end whose range took them in
    // would end the call at a queued input.
    const w = world(on)
    const A = 'e0000001-1111-4111-8111-111111111111'
    const B = 'e0000002-1111-4111-8111-111111111111'
    const ID = (n: number) => `7a1b2c3d-1111-4222-8333-${944455556000 + n}`
    await prompt($, P1)
    await $.turn.start({ text: 'run', turnId: 't1' })
    await answer($, R1)
    await $.session.receive({ origin: { kind: 'peer' }, text: `<<MV2 follow-up id=${ID(1)}>>first<</MV2>>` })
    await $.session.receive({ origin: { kind: 'peer' }, text: `<<MV2 follow-up id=${ID(2)}>>second<</MV2>>` })
    await done($, D1)
    await $.turn.complete(complete('t1') as never)
    await mv2Prompt($, A, 'first')
    await mv2Prompt($, B, 'second')
    w.disk.push(P1, R1, D1, A, B)  // all on disk before the end is proved
    await $.turn.start({ text: 'second', turnId: 't2' })
    await until(w, () => w.turns().length >= 3)
    expect(w.turns()).toEqual([
      edge({ through: P1, starting: true }),
      edge({ through: D1, ending: 'finished' }),
      edge({ through: B, starting: true, attempts: { [A]: ID(1), [B]: ID(2) } })])
  })

  test("an input stored while Claude's part of turn.complete runs is past the call's end, and its report carries its delivery", async ($, on) => {
    // qa-claude's CTG-1: Claude can store a follow-up queued behind a call before its own part of turn.complete has
    // returned. In the call's end it would be ended at once with the call's state, and a report proved before that
    // end took its delivery but went after it, so core started it from the end with no message.
    const w = world(on)
    const A = 'e0000001-1111-4111-8111-111111111111'
    const ID = '7a1b2c3d-1111-4222-8333-944455556001'
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'run', turnId: 't1' })
    await answer($, R1)
    await $.session.receive({ origin: { kind: 'peer' }, text: `<<MV2 follow-up id=${ID}>>first<</MV2>>` })
    let release = () => {}
    w.heldHooks.complete = new Promise<void>((resolve) => { release = resolve })
    const completing = $.turn.complete(complete('t1') as never)
    await w.clock.settle()
    await mv2Prompt($, A, 'first')
    await done($, D1)
    w.disk.push(R1, A, D1)
    await w.clock.advance(100)
    w.heldHooks.complete = undefined
    release()
    await completing
    await until(w, () => w.turns().some((t) => t.ending === 'finished') && w.turns().some((t) => t.through === A || t.through === D1))
    const end = w.turns().find((t) => t.ending === 'finished')
    expect(end?.through).toBe(R1)  // the call's own last row, never the input after it
    const covering = w.turns().find((t) => t.through === A || t.through === D1)
    expect(covering?.attempts).toEqual({ [A]: ID })
  })

  test("a delivery goes with the first report to cover its row, though a later report was proved first", async () => {
    // Reports are proved in any order (a read can fail and be retried) but go in theirs: a delivery claimed by the one
    // proved first would reach core after the start it belongs to had gone without it.
    const [A, B] = ['e0000001-1111-4111-8111-111111111111', 'e0000002-1111-4111-8111-111111111111']
    stored.loaded(false, 's1')
    for (const [uuid, id] of [[A, 'm1'], [B, 'm2']] as const) stored.noted(stored.admit('s1', true), 's1', uuid, id)
    const rows = stored.queue('s1')!
    stored.noted(stored.admit('s1', true), 's1', P1, undefined)
    const start = stored.queue('s1', { starting: true })!
    stored.fill(start, P1)  // proved first
    stored.fill(rows, B)
    const sent = stored.batch(8)
    expect(sent.map((report) => [report.event?.through, report.event?.attempts])).toEqual([[B, { [A]: 'm1', [B]: 'm2' }], [P1, {}]])
    stored.take(sent)
  })

  test("a row the call stores after Claude's part of turn.complete returns, before its end is proved, is in that end", async ($, on) => {
    // qa-claude's CTG-3: Claude can store a call's turn_duration row after its own part of turn.complete has
    // returned; an end drawn there named the reply row, not the turn's own end row.
    const w = world(on)
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await answer($, R1)
    await $.turn.complete(complete('t1') as never)
    await w.clock.advance(50)
    await done($, D1)
    w.disk.push(R1, D1)
    await until(w, () => w.turns().some((t) => t.ending === 'finished'))
    expect(w.turns().find((t) => t.ending === 'finished')?.through).toBe(D1)
  })

  test("an immediate command run mid-call stores its rows between the reply and turn_duration, and the end reaches turn_duration", async ($, on) => {
    // Claude 2.1.332's order (qa-claude's CTG-3, probed live): the command's two engine rows come as turn.complete runs,
    // one before Claude's part returns and one after, then turn_duration, and the file gets all of them in one later
    // write. Taken for inputs, those rows would end the call's range at the reply.
    const w = world(on)
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await until(w, () => w.turns().length >= 1)
    await answer($, R1)
    const [X1, X2] = ['e1111111-1111-4111-8111-111111111111', 'e2222222-2222-4222-8222-222222222222']
    let release = () => {}
    w.heldHooks.complete = new Promise<void>((resolve) => { release = resolve })
    const ending = $.turn.complete(complete('t1') as never)
    await row($, X1, 'command', { kind: 'engine' }, { type: 'system' })
    release()
    await ending
    await row($, X2, 'command', { kind: 'engine' }, { type: 'system' })
    await done($, D1)
    await w.clock.advance(60)
    w.disk.push(R1, X1, X2, D1)
    await until(w, () => w.turns().some((t) => t.ending === 'finished'))
    expect(w.turns().find((t) => t.ending === 'finished')?.through).toBe(D1)
  })

  test("a steer stored mid-call goes with its delivery once its rows are in, in its place before the call's end", async ($, on) => {
    // The join's delivery is how core tells a plugin which mv2 message it was; sent only with the call's end, the join
    // would come after work the agent did on it.
    const w = world(on)
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'run', turnId: 't1' })
    await $.session.receive({ origin: { kind: 'peer' }, text: `<<MV2 steer id=${STEER}>>Rebase first.<</MV2>>` })
    await steerRow($, J1, 'Rebase first.')
    w.disk.push(J1)
    // The call goes on storing rows 100 ms apart: they don't put off the steer's report.
    const [T1, T2, T3] = ['b5555555-5555-4555-8555-555555555555', 'b6666666-6666-4666-8666-666666666666', 'b7777777-7777-4777-8777-777777777777']
    for (const id of [T1, T2, T3]) {
      await w.clock.advance(100)
      await answer($, id)
      w.disk.push(id)
    }
    expect(w.turns()).toEqual([edge({ through: P1, starting: true }), edge({ through: T1, attempts: { [J1]: STEER } })])
    await answer($, R1)
    await done($, D1)
    await $.turn.complete(complete('t1') as never)
    w.disk.push(R1, D1)
    await until(w, () => w.turns().length >= 3)
    expect(w.turns()[2]).toEqual(edge({ through: D1, ending: 'finished' }))
  })

  test("a command's rows stored mid-call go in one report, though its caveat is an outside input of its own", async ($, on) => {
    // Core credits a slash run from its name row only with its caveat in the same report; a report drawn right after
    // the caveat would leave the name row, and the run's id, to the next one, and the turn would read as the harness's.
    const w = world(on)
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'run', turnId: 't1' })
    await until(w, () => w.turns().length >= 1)
    const [C, N] = ['c1111111-1111-4111-8111-111111111111', 'c2222222-2222-4222-8222-222222222222']
    const stamp = { kind: 'plugin', name: 'multiverse' }
    await row($, C, 'command', stamp, { type: 'user', isMeta: true })
    w.disk.push(C)
    await w.clock.advance(20)  // Claude writes the name row a moment later
    await row($, N, 'command', stamp, { type: 'user' })
    w.disk.push(N)
    await until(w, () => w.turns().length >= 2)
    await w.clock.advance(1000)
    expect(w.turns()).toEqual([edge({ through: P1, starting: true }), edge({ through: N })])
  })

  test("a steer's quiet wait running out while the call's end is proved leaves the end to reach turn_duration", async ($, on) => {
    // A report queued then would draw the end's range at the rows stored so far, and the end would name the reply.
    const w = world(on)
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await until(w, () => w.turns().length >= 1)
    await answer($, R1)
    await steerRow($, J1, 'late steer')
    await w.clock.advance(100)  // the steer's 150 ms wait is running
    await $.turn.complete(complete('t1') as never)
    await w.clock.advance(60)  // it runs out while the end is proved
    await done($, D1)
    w.disk.push(R1, J1, D1)
    await until(w, () => w.turns().some((t) => t.ending === 'finished'))
    await w.clock.advance(1000)
    expect(w.turns()).toEqual([edge({ through: P1, starting: true }), edge({ through: D1, ending: 'finished' })])
  })

  test("a switch with no SessionEnd before it, as a fork, sends the old conversation's rows at once, its open end with them", async ($, on) => {
    // Left to the quiet wait, a follow-up stored as the call ended would be reported after the move, and core takes a
    // conversation's reports only while it is the agent's.
    const w = world(on)
    const F1 = 'b8888888-8888-4888-8888-888888888888'
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await until(w, () => w.turns().length >= 1)
    await answer($, R1)
    let release = () => {}
    w.heldHooks.complete = new Promise<void>((resolve) => { release = resolve })
    const ending = $.turn.complete(complete('t1') as never)
    await mv2Prompt($, F1, 'queued behind the call')
    release()
    await ending
    await done($, D1)
    w.disk.push(R1, F1, D1)
    await $.classic.SessionStart({ source: 'fork', session_id: 's2' } as never)
    await until(w, () => w.moves.length > 0, 80, 100)
    await w.clock.advance(2000)
    const before = w.reports.slice(0, w.moves[0]!.after).filter((r) => r.session === 's1').flatMap((r) => r.turns)
    expect(before.map((r) => r.through)).toEqual([P1, R1, D1])
  })

  test("a call ends finished on an answer or a refusal, interrupted on Esc, and error on an error", async ($, on) => {
    // The ending is the one thing core can't read from the rows: an Esc or an error leaves the same rows a finished
    // call might.
    const w = world(on)
    const cases: [string, boolean, string][] = [['answer', false, 'finished'], ['refusal', false, 'finished'],
      ['aborted', true, 'interrupted'], ['error', false, 'error']]
    let n = 0
    for (const [reason, aborted] of cases) {
      const input = `c000000${++n}-1111-4111-8111-111111111111`
      await prompt($, input)
      await $.turn.start({ text: 'go', turnId: `t${n}` })
      await $.turn.complete(ended(`t${n}`, reason, aborted) as never)
      w.disk.push(input)
      await until(w, () => w.turns().filter((t) => t.ending !== null).length >= n)
    }
    expect(w.turns().filter((t) => t.ending !== null).map((t) => t.ending)).toEqual(cases.map(([, , state]) => state))
  })

  test("a call Claude continues on its own, with no new input, is a plain report, not a start", async ($, on) => {
    // When core can't read the rows in time it publishes one start for a `starting` report, so one for a continuation
    // would be a turn that never was.
    const w = world(on)
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await answer($, R1)
    w.disk.push(R1)
    await $.turn.start({ text: '', turnId: 't1' })
    await until(w, () => w.turns().length >= 2)
    expect(w.turns()).toEqual([edge({ through: P1, starting: true }), edge({ through: R1 })])
  })

  test("a row still being stored as a call starts is waited for, so the start covers it", async ($, on) => {
    // Its append can still be running when Claude fires turn.start: a report without it would leave core a start
    // with the input missing from its range.
    const w = world(on)
    const held = w.hold(P1)
    const first = prompt($, P1)
    await held.reached
    await prompt($, P2)
    const starting = $.turn.start({ text: 'both', turnId: 't1' })
    w.disk.push(P1, P2)
    await w.clock.advance(100)
    expect(w.turns()).toEqual([])
    held.release()
    await first
    await starting
    await until(w, () => w.turns().length > 0)
    expect(w.turns()).toEqual([edge({ through: P2, starting: true })])
    expect(w.reports.some((r) => r.status === 'working')).toBe(true)
  })

  test("rows stored between calls go once they stop arriving, and a call starting meanwhile takes them in", async ($, on) => {
    // A local command's rows end no call, so nothing else would report them; reported row by row, a prompt stored
    // just before its call would be reported before the call's start, with the agent still idle.
    const w = world(on)
    const [C, N, O] = ['c1111111-1111-4111-8111-111111111111', 'c2222222-2222-4222-8222-222222222222', 'c3333333-3333-4333-8333-333333333333']
    for (const id of [C, N, O]) {
      await row($, id, 'command', { kind: 'unclassified' }, { type: 'user' })
      w.disk.push(id)
      await w.clock.advance(100)
    }
    expect(w.turns()).toEqual([])
    await until(w, () => w.turns().length > 0, 10, 50)
    expect(w.turns()).toEqual([edge({ through: O })])
    await prompt($, P1)
    w.disk.push(P1)
    await w.clock.advance(50)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await until(w, () => w.turns().length > 1, 20, 100)
    await w.clock.advance(1000)
    expect(w.turns()).toEqual([edge({ through: O }), edge({ through: P1, starting: true })])
  })

  test("after a compaction returns, worked or failed, the file is reported up to its last row, one the mod never saw", async ($, on) => {
    // Claude writes a compaction's boundary and summary, and a /compact's output, without session.append: a report
    // naming only rows the mod saw would leave them uncovered until some later report. A manual compaction that
    // fails may leave its /compact no output to end it, so its report says how it ended; one that worked, or an
    // automatic one, ends no command.
    const w = world(on)
    await row($, P1, 'command', { kind: 'composer' }, { type: 'user' })
    w.disk.push(P1)
    // The kit replaces a failing hook's error with its own, so Esc's ("API Error: Request was aborted.", read as
    // interrupted) is seen live only.
    const cases: [string, string | undefined, string | undefined][] = [
      ['manual', undefined, undefined], ['manual', 'API Error: overloaded', 'error'], ['auto', 'API Error: overloaded', undefined]]
    let n = 0
    for (const [trigger, error, ending] of cases) {
      const last = `d${++n}111111-1111-4111-8111-111111111111`
      w.compactError.message = error
      await $.session.compact({ trigger, messages: [{ role: 'user', text: 'Earlier', toolUses: [] }] } as never).catch(() => {})
      w.disk.push(`d${n}000000-1111-4111-8111-111111111111`, last)  // a boundary and a summary, say
      await until(w, () => w.turns().some((t) => t.through === last))
      const report = w.turns().find((t) => t.through === last)
      expect([trigger, error, report?.command_ending]).toEqual([trigger, error, ending])
      expect({ ...report, command_ending: undefined }).toEqual({ ...edge({ through: last }), command_ending: undefined })
    }
  })

  // Claude stores a typed /compact's row as it's typed but writes it to the file only once the compaction has run, and
  // never when Esc aborts it. A report that named it before then became the next report's start, past the caveat
  // Claude writes before it, so the command's turn got no events (qa-claude's CTG-4 and CTG-5).
  async function typedCompact($: Raise & { turn: { start: (input: never) => Promise<unknown>; complete: (input: never) => Promise<unknown> };
    session: { compact: (input: never) => Promise<unknown> } }, w: W, worked: boolean) {
    const [COMPACT, BOUNDARY, SUMMARY, CAVEAT, OUT] = ['c9000000-1111-4111-8111-111111111111', 'c9100000-1111-4111-8111-111111111111',
      'c9200000-1111-4111-8111-111111111111', 'c9300000-1111-4111-8111-111111111111', 'c9400000-1111-4111-8111-111111111111']
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'go', turnId: 't1' } as never)
    await $.turn.complete(complete('t1') as never)
    await until(w, () => w.turns().length >= 2)
    let finish = () => {}
    w.heldHooks.compact = new Promise<void>((resolve) => { finish = resolve })
    if (!worked) w.compactError.message = 'API Error: Request was aborted.'
    await row($, COMPACT, 'note', { kind: 'engine' }, { type: 'user', content: [{ type: 'text', text: '/compact' }] })
    const compaction = $.session.compact({ trigger: 'manual', messages: [{ role: 'user', text: 'Earlier', toolUses: [] }] } as never)
      .catch(() => {})
    for (let i = 0; i < 30; i++) await w.clock.advance(100)  // the compaction still runs: the row isn't written yet
    w.disk.push(...(worked ? [BOUNDARY, SUMMARY, CAVEAT, COMPACT, OUT] : [CAVEAT]))
    w.heldHooks.compact = undefined
    finish()
    await compaction
    const last = worked ? OUT : CAVEAT
    await until(w, () => w.turns().some((t) => t.through === last), 40, 100)
    expect(w.chain().slice(2).map(({ command_ending: _, ...rest }) => rest)).toEqual([edge({ through: last, since: P1 })])
  }

  test("a typed /compact that works: no report ends at its row before Claude writes it", async ($, on) => {
    await typedCompact($ as never, world(on), true)
  })

  test("a typed /compact Esc stops: no report ends at its row, which Claude never writes", async ($, on) => {
    await typedCompact($ as never, world(on), false)
  })

  test("a report the file never proves in time names the newest row it noted, at its bound by the clock", async ($, on) => {
    // Core needs a covered row to go on from; a report that waited for ever would hold every later report and the
    // agent's idle behind it.
    const w = world(on)
    await prompt($, P1)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await until(w, () => w.turns().length > 0, 30, 100)
    expect(w.turns()).toEqual([edge({ through: P1, starting: true })])
    expect(w.clock.now()).toBeLessThanOrEqual(2200)
  })

  test("a conversation's first report this load names its first noted row, and every later one where the last ended", async ($, on) => {
    // Core covers from the first row this load noted, or after its own last covered row, whichever is later: a
    // conversation's rows from before the load are never derived again, and a gap never replays.
    const w = world(on)
    const [O1, O2] = ['f1111111-1111-4111-8111-111111111111', 'f2222222-2222-4222-8222-222222222222']
    w.disk.push(O1, O2)
    await $.session.start({ cwd: '/w' } as never)
    await w.clock.settle()
    await prompt($, P1)
    await prompt($, P2)  // queued behind it: the first report covers both, and starts at the first
    w.disk.push(P1, P2)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await until(w, () => w.turns().length > 0)
    await $.turn.complete(complete('t1') as never)
    await until(w, () => w.turns().length > 1)
    expect(w.chain()).toEqual([edge({ through: P2, starting: true, first: P1 }), edge({ through: P2, ending: 'finished', since: P2 })])
  })

  test("a first report whose range holds no row this load noted covers nothing, though a later row is noted before it goes", async ($, on) => {
    // A reload mid-call: the first report is that call's end, with none of its rows noted by this load; an input queued
    // behind it, noted while the end is being proved, is past its range, and named as its first row it would put the
    // range's start after its end.
    const w = world(on)
    const [O1, O2] = ['f1111111-1111-4111-8111-111111111111', 'f2222222-2222-4222-8222-222222222222']
    w.disk.push(O1, O2)
    await $.session.start({ cwd: '/w' } as never)
    await w.clock.settle()
    const ending = $.turn.complete(complete('t1') as never)
    await ending
    await mv2Prompt($, P2, 'queued')
    await until(w, () => w.turns().length > 0)
    expect(w.chain()[0]).toEqual(edge({ through: O2, ending: 'finished', since: O2 }))
  })

  test("a first report's first row needs no read of the file: a failed read or a tail past it changes nothing", async ($, on) => {
    // A reload mid-call can make its first report the call's end, after more tool output than a read's 256 KiB tail.
    const w = world(on)
    const PAD = 'f5555555-5555-4555-8555-555555555555'
    w.disk.push('f1111111-1111-4111-8111-111111111111')
    w.failing.reads = 3
    await $.session.start({ cwd: '/w' } as never)
    await w.clock.settle()
    await prompt($, P1)
    await $.turn.start({ text: 'go', turnId: 't1' })
    w.disk.length = 0  // the file's tail now holds only the call's large output
    w.disk.push({ type: 'user', uuid: PAD, message: { role: 'user', content: 'x'.repeat(300000) } }, R1)
    await until(w, () => w.turns().length > 0, 30, 100)
    expect(w.chain()[0]).toEqual(edge({ through: P1, starting: true, first: P1 }))
  })

  test("a first report with no row noted yet covers nothing, and the next one names the first row", async ($, on) => {
    // Right after a load, a compaction's report may come before the plugin noted any row: naming none would read as
    // a conversation with no rows before, and core would publish them all.
    const w = world(on)
    const [O1, O2] = ['f1111111-1111-4111-8111-111111111111', 'f2222222-2222-4222-8222-222222222222']
    w.disk.push(O1, O2)
    await $.session.start({ cwd: '/w' } as never)
    await w.clock.settle()
    await $.session.compact({ trigger: 'auto', messages: [{ role: 'user', text: 'Earlier', toolUses: [] }] } as never)
    await until(w, () => w.turns().length > 0)
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await until(w, () => w.turns().length > 1)
    expect(w.chain()).toEqual([edge({ through: O2, since: O2 }), edge({ through: P1, starting: true, first: P1 })])
  })

  test("a hot reload marks the first report of the conversation it started in, once, and no other conversation's", async ($, on) => {
    // Core goes on from its own last covered row of the launch only on that mark: rows stored while neither the old
    // plugin nor the new one noted them (a follow-up taken in during the reload) are covered, not lost; a new launch
    // has no such row, so its first report covers from `first` as always.
    const w = world(on)
    w.known.set('/agent/runtime.json', JSON.stringify({ launch_id: 'launch-1', native_bridge: 'claude-mod-v4' }))
    await $.session.start({ cwd: '/w' } as never)
    await w.clock.settle()
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await $.turn.complete(complete('t1') as never)
    await until(w, () => w.turns().length >= 2)
    await $.classic.SessionStart({ source: 'clear', session_id: 's2' } as never)
    await prompt($, P2)
    w.disk.push(P2)
    await $.turn.start({ text: 'new', turnId: 't2' })
    await until(w, () => w.stored().some((t) => t.through === P2), 80, 100)
    expect(w.stored().map((t) => [t.session, t.through, t.reload ?? false])).toEqual(
      [['s1', P1, true], ['s1', P1, false], ['s2', P2, false]])
  })

  test("a delivery's receipt names its row, its launch and its conversation", async ($, on) => {
    // How a later load of the launch knows that row's delivery after a hot reload: the load that stored it may unload
    // before its report carries it, and the later one never sees the row stored (qa-claude's CTG-8).
    const w = world(on)
    const A = 'e0000001-1111-4111-8111-111111111111'
    const ID = '7a1b2c3d-1111-4222-8333-944455556001'
    await prompt($, P1)
    await $.turn.start({ text: 'run', turnId: 't1' })
    await $.session.receive({ origin: { kind: 'peer' }, text: `<<MV2 follow-up id=${ID}>>first<</MV2>>` })
    await $.turn.complete(complete('t1') as never)
    await mv2Prompt($, A, 'first')
    await w.clock.settle()
    expect(JSON.parse(w.written.get(`/agent/claude-receipts/${ID}.json`) ?? 'null')).toEqual(
      { id: ID, route: 'prompt', at: expect.any(Number), row: A, launch: 'launch-1', session: 's1' })
  })

  test("after a hot reload, the first report carries the deliveries an earlier load's receipts name for rows it didn't note, before the load's first status", async ($, on) => {
    // qa-claude's CTG-8: Claude stores two follow-ups taken in behind a call, then reloads the plugin before the old
    // load's report goes. Core derives their turns from the reload's window; without their deliveries it credits them
    // to the harness, and with the load's first status ahead of that report, the old call's end comes after the idle.
    const w = world(on)
    w.known.set('/agent/runtime.json', JSON.stringify({ launch_id: 'launch-1', native_bridge: 'claude-mod-v4' }))
    const [A, B, C, N1] = ['e0000001-1111-4111-8111-111111111111', 'e0000002-1111-4111-8111-111111111111',
      'e0000003-1111-4111-8111-111111111111', 'e0000004-1111-4111-8111-111111111111']
    const ID = (n: number) => `7a1b2c3d-1111-4222-8333-${944455556000 + n}`
    const mine = { launch: 'launch-1', session: 's1' }
    const receipts = [
      { id: ID(1), route: 'prompt', at: -400, row: A, ...mine },
      { id: ID(2), route: 'prompt', at: -390, row: B, ...mine },
      { id: ID(3), route: 'prompt', at: -380 },                                         // an older mod's: no row
      { id: ID(4), route: 'prompt', at: -370, row: 'x4', launch: 'launch-0', session: 's1' },  // another launch's
      { id: ID(5), route: 'prompt', at: -360, row: 'x5', launch: 'launch-1', session: 's0' },  // another conversation's
      { id: ID(6), route: 'prompt', at: -90000, row: 'x6', ...mine },                    // long before the reload
      { id: ID(7), route: 'prompt', at: -350, row: C, ...mine },                         // two receipts name C
      { id: ID(8), route: 'prompt', at: -340, row: C, ...mine },
      { id: ID(9), route: 'prompt', at: -330, row: N1, ...mine },                        // a row this load notes
    ]
    w.listed.set('/agent/claude-receipts', receipts.map((r) => ({ name: `${r.id}.json`, mtimeMs: r.at })))
    for (const r of receipts) w.known.set(`/agent/claude-receipts/${r.id}.json`, JSON.stringify(r))
    w.disk.push(P1, R1, D1, A, B, C)  // the old load's call and the inputs it took in, all before the reload
    await $.session.start({ cwd: '/w' } as never)
    await row($, N1, 'notice', { kind: 'engine' }, { type: 'system' })  // Claude's notice of the reload
    w.disk.push(N1)
    await until(w, () => w.reports.length > 0)
    expect(w.reports[0]?.turns).toEqual([edge({ through: N1, first: N1, reload: true, attempts: { [A]: ID(1), [B]: ID(2) } })])
  })

  test("after a hot reload whose session id lookup never answers, the load's first status still goes, within 2 s", async ($, on) => {
    // The receipts are read for the conversation the load started in: a lookup that hangs must not hold every report
    // (status and prompt events) for good, where the mod before this sent the status at once.
    const w = world(on)
    w.known.set('/agent/runtime.json', JSON.stringify({ launch_id: 'launch-1', native_bridge: 'claude-mod-v4' }))
    w.idHeld.until = new Promise<void>(() => {})
    await $.session.start({ cwd: '/w' } as never)
    await until(w, () => w.reports.length > 0, 30, 100)
    expect([w.reports[0]?.status, w.clock.now() <= 2200]).toEqual(['idle', true])
  })

  test("after a hot reload with no row stored, the load's first status still goes, within 2 s", async ($, on) => {
    // Held for a first report that never comes, mv2 would show the agent as the earlier load left it.
    const w = world(on)
    w.known.set('/agent/runtime.json', JSON.stringify({ launch_id: 'launch-1', native_bridge: 'claude-mod-v4' }))
    await $.session.start({ cwd: '/w' } as never)
    await w.clock.advance(1000)
    expect(w.reports).toEqual([])
    await until(w, () => w.reports.length > 0, 20, 100)
    expect([w.reports[0]?.status, w.clock.now() <= 2200]).toEqual(['idle', true])
  })

  test("a reload mid-call marks its empty first report only, and a conversation it switches to at once is never marked", async ($, on) => {
    // Marked again, a later report would let core re-cover after its own row; marked on a conversation the load
    // switched to, core would cover that conversation from a row of the one it left.
    const w = world(on)
    w.known.set('/agent/runtime.json', JSON.stringify({ launch_id: 'launch-1', native_bridge: 'claude-mod-v4' }))
    const [O1, O2] = ['f1111111-1111-4111-8111-111111111111', 'f2222222-2222-4222-8222-222222222222']
    w.disk.push(O1, O2)
    await $.session.start({ cwd: '/w' } as never)
    await w.clock.settle()
    await $.turn.complete(complete('t0') as never)  // the call the reload came in, none of its rows noted
    await until(w, () => w.turns().length >= 1)
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'go', turnId: 't1' })
    await until(w, () => w.turns().length >= 2)
    expect(w.chain().map((t) => [t.through, t.since ?? null, t.first ?? null, t.reload ?? false])).toEqual(
      [[O2, O2, null, true], [P1, null, P1, false]])
    await $.session.start({ cwd: '/w' } as never)  // a second reload, then a /clear before its conversation reports
    await w.clock.settle()
    await $.classic.SessionStart({ source: 'clear', session_id: 's3' } as never)
    await prompt($, P2)
    w.disk.push(P2)
    await $.turn.start({ text: 'new', turnId: 't2' })
    await until(w, () => w.stored().some((t) => t.through === P2), 80, 100)
    expect(w.stored().filter((t) => t.session === 's3').map((t) => t.reload ?? false)).toEqual([false])
  })

  test("a task launch's first composer prompt is its startup input, once; a later call has none", async ($, on) => {
    // Core credits a task or a wake to mv2 by this witness: a second call carrying it would credit the wrong prompt.
    const w = world(on, { MV2_FIRST_TASK: '1' })
    await $.session.start({ cwd: '/w' } as never)
    await w.clock.settle()
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'task', turnId: 't1' })
    await $.turn.complete(complete('t1') as never)
    await prompt($, P2)
    w.disk.push(P2)
    await $.turn.start({ text: 'next', turnId: 't2' })
    await until(w, () => w.turns().length >= 3)
    expect(w.turns().map((t) => t.task ?? null)).toEqual([P1, null, null])
  })

  // Claude switches, and names the new conversation in its process file, only once its SessionEnd hooks return; any
  // mv2 read after that rebinds the agent itself (qa-claude's Q-5), so the old conversation's rows must reach core
  // first, and core takes a conversation's reports only once the move to it is recorded.
  async function heldSwitch($: Raise & { turn: { start: (input: never) => Promise<unknown>; complete: (input: never) => Promise<unknown> };
    classic: { SessionEnd: (input: never) => Promise<unknown>; SessionStart: (input: never) => Promise<unknown> } },
    w: W, reason: string) {
    await prompt($, P1)
    await $.turn.start({ text: 'go', turnId: 't1' } as never)
    await answer($, R1)
    await done($, D1)
    await $.turn.complete(complete('t1') as never)  // its rows aren't in the file yet: its end is still being proved
    let atSwitch = -1
    const ending = $.classic.SessionEnd({ reason } as never).then(() => { atSwitch = w.reports.length })
    await w.clock.advance(300)
    expect(atSwitch).toBe(-1)  // Claude waits
    const OUT = 'd5555555-5555-4555-8555-555555555555'
    w.disk.push(P1, R1, D1, OUT)
    await until(w, () => atSwitch >= 0, 30, 50)
    await ending
    const sent = w.stored().slice(0, w.reports.slice(0, atSwitch).reduce((n, r) => n + r.turns.length, 0))
    expect(sent.filter((t) => t.session === 's1').map((t) => t.through)).toEqual([P1, D1, OUT])
    await $.classic.SessionStart({ source: reason, session_id: 's2' } as never)
    await prompt($, P2)
    w.disk.push(P2)
    await $.turn.start({ text: 'new', turnId: 't2' } as never)
    await until(w, () => w.moves.length > 0 && w.stored().some((t) => t.through === P2), 80, 100)
    expect(w.moves.map((m) => [m.previous, m.session, m.reason])).toEqual([['s1', 's2', reason]])
    const after = w.reports.findIndex((r) => r.turns.some((t) => t.through === P2))
    expect([w.reports[after]?.session, after >= (w.moves[0]?.after ?? Infinity)]).toEqual(['s2', true])
  }

  test("a /clear's SessionEnd hands the old conversation's rows to core before the switch, and the new one's go after the move", async ($, on) => {
    await heldSwitch($ as never, world(on), 'clear')
  })

  test("a typed /resume's SessionEnd does the same", async ($, on) => {
    await heldSwitch($ as never, world(on), 'resume')
  })

  test("two /clears: the moves go in order from the conversation core has, and each one's reports after the move to it", async ($, on) => {
    // With the second /clear before Claude names the first one's conversation, that move can't be recorded at all;
    // the next goes from the conversation core still has, and a report sent before its conversation's move is lost.
    const w = world(on)
    await answer($, R1)  // the session is known: s1
    await $.classic.SessionStart({ source: 'clear', session_id: 's2' } as never)
    await $.classic.SessionStart({ source: 'clear', session_id: 's3' } as never)
    await until(w, () => w.moves.length > 0, 80, 100)
    await prompt($, P1)
    w.disk.push(P1)
    await $.classic.SessionStart({ source: 'clear', session_id: 's4' } as never)
    await until(w, () => w.moves.length > 1, 80, 100)
    expect(w.moves.map((m) => [m.previous, m.session])).toEqual([['s1', 's3'], ['s3', 's4']])
    const p1 = w.reports.findIndex((r) => r.turns.some((t) => t.through === P1))
    expect([w.reports[p1]?.session, p1 >= (w.moves[0]?.after ?? Infinity), p1 < (w.moves[1]?.after ?? -1)]).toEqual(['s3', true, true])
  })

  // Every wake and mv2 resume starts Claude with --resume, and Claude raises classic.SessionStart with source resume
  // as it starts, after session.start or inside its own part. Taken as a switch, it moved nothing but reset the load,
  // so the wake's first prompt lost its startup-input witness, which core uses to credit a Claude wake to mv2.
  async function startupResume($: Raise & { session: { start: (input: never) => Promise<unknown> };
    classic: { SessionStart: (input: never) => Promise<unknown> }; turn: { start: (input: never) => Promise<unknown> } },
    w: W, inside: boolean) {
    let finish = () => {}
    if (inside) w.heldHooks.start = new Promise<void>((resolve) => { finish = resolve })
    const start = $.session.start({ cwd: '/w' } as never)
    if (inside) await w.clock.settle()
    else await start
    await $.classic.SessionStart({ source: 'resume', session_id: 's1' } as never)
    if (inside) {
      w.heldHooks.start = undefined
      finish()
      await start
    }
    await prompt($, P1)
    w.disk.push(P1)
    await $.turn.start({ text: 'wake', turnId: 't1' } as never)
    await until(w, () => w.turns().length > 0, 30, 100)
    expect([w.moves, w.turns().map((t) => t.task)]).toEqual([[], [P1]])
  }

  test("a resumed launch's startup resume after session.start is no switch: the wake's prompt keeps its witness", async ($, on) => {
    await startupResume($ as never, world(on, { MV2_FIRST_TASK: '1' }), false)
  })

  test("a resumed launch's startup resume inside session.start's own part is no switch either", async ($, on) => {
    await startupResume($ as never, world(on, { MV2_FIRST_TASK: '1' }), true)
  })

  // From 2.1.334 Claude raises classic.SessionStart again for a plugin that finished loading after its session started.
  // Counted twice, it would move the agent twice or reset what the load knows, such as the wake's startup witness.
  test('a session start heard twice moves the agent once and loses nothing the mod holds', async ($, on) => {
    const w = world(on)
    await answer($, R1)  // the session is known: s1
    for (const [source, session] of [['startup', 's1'], ['resume', 's1'], ['clear', 's2'], ['fork', 's3']] as const) {
      for (let heard = 0; heard < 2; heard++) await $.classic.SessionStart({ source, session_id: session } as never)
      await until(w, () => w.moves.some((m) => m.session === session), 20, 100)
    }
    await w.clock.advance(5000)
    expect(w.moves.map((m) => [m.previous, m.session, m.reason])).toEqual([['s1', 's2', 'clear'], ['s2', 's3', 'fork']])
    await prompt($, P1)
    w.disk.push(P1)
    for (const source of ['startup', 'resume', 'clear', 'fork']) await $.classic.SessionStart({ source, session_id: 's3' } as never)
    await $.turn.start({ text: 'go', turnId: 't1' } as never)
    await until(w, () => w.stored().some((s) => s.through === P1), 30, 100)
    const mine = w.stored().filter((s) => s.through === P1)
    expect(mine).toEqual([{ ...edge({ through: P1, starting: true, first: P1 }), session: 's3' }])
    expect(w.moves.length).toBe(2)
  })

  test("a wake's startup resume heard twice keeps the wake's witness", async ($, on) => {
    const w = world(on, { MV2_FIRST_TASK: '1' })
    await $.session.start({ cwd: '/w' } as never)
    for (let heard = 0; heard < 2; heard++) await $.classic.SessionStart({ source: 'resume', session_id: 's1' } as never)
    await prompt($, P1)
    await $.classic.SessionStart({ source: 'resume', session_id: 's1' } as never)  // and once more, after its prompt
    w.disk.push(P1)
    await $.turn.start({ text: 'wake', turnId: 't1' } as never)
    await until(w, () => w.turns().length > 0, 30, 100)
    expect([w.moves, w.turns().map((s) => s.task)]).toEqual([[], [P1]])
  })

  test("a /resume moves the agent as a /clear does, and the resumed conversation's first report names its first row", async ($, on) => {
    // A typed /resume raises no session.start (2.1.332), and the conversation it resumes holds rows of an earlier
    // launch: its reports must go under it, and core must not derive those rows again.
    const w = world(on)
    const [OLD1, OLD2] = ['f3333333-3333-4333-8333-333333333333', 'f4444444-4444-4444-8444-444444444444']
    await answer($, R1)  // the session is known: s1
    await $.classic.SessionStart({ source: 'clear', session_id: 's2' } as never)
    await until(w, () => w.moves.length > 0, 20, 100)
    w.files.set('/home/.claude/projects/p/s0.jsonl', [OLD1, OLD2, P2])
    await $.classic.SessionStart({ source: 'resume', session_id: 's0' } as never)
    await until(w, () => w.moves.length > 1, 20, 100)
    await prompt($, P2)
    await $.turn.start({ text: 'again', turnId: 't2' })
    await until(w, () => w.stored().some((t) => t.through === P2), 30, 100)
    expect(w.moves.map((m) => [m.previous, m.session, m.reason])).toEqual([['s1', 's2', 'clear'], ['s2', 's0', 'resume']])
    expect(w.stored().find((t) => t.through === P2)).toEqual({ ...edge({ through: P2, starting: true, first: P2 }), session: 's0' })
    expect(w.stored().filter((t) => t.session === 's2').map((t) => t.since)).toEqual([])
  })
})
