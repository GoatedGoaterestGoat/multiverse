// Typeahead for /multiverse: which rows each position offers, and how the catalog and the
// agent list are read (in the background, kept briefly, never waited on, no rows on failure).
// The test's hooks stand in for the host: `mv2` runs and the engine's own rows.
import type { On, PromptAutocompleteInput, PromptAutocompleteResult } from 'claude-code'
import { describe, expect, mock, test } from 'claude-code/testing'
import { agentRows, catalogEntries, catalogRows, suggest, LIST_FIELDS } from '../hooks/index'

// What `mv2 catalog --json` prints.
const CATALOG = JSON.stringify([
  { kind: 'skills', name: 'coordination', description: 'Spawn, inspect and communicate with agents.', path: '/u/skills/coordination' },
  { kind: 'skills', name: 'mv2-help', description: 'Explain mv2 capabilities.', path: '/u/skills/mv2-help' },
  { kind: 'commands', name: 'help', description: 'Explain the current universe.', path: '/u/commands/help' },
  { kind: 'workflows', name: 'review', description: 'Review a change.', path: '/u/workflows/review' },
  { kind: 'harnesses', name: 'claude', description: 'Claude Code.', path: '/u/harnesses/claude' },
])
const entries = (...list: [string, string, string?][]) => list.map(([kind, name, description]) => ({ kind, name, description }))
const UNIVERSE = '/u'
const AGENTS = [
  { id: 'self-id', name: 'claude-support', universe: UNIVERSE, live: 'alive', status: 'working', phase: 'working' },
  { id: 'a1', name: 'mv2-lead', universe: UNIVERSE, live: 'alive', status: 'idle', phase: 'working' },
  { id: 'a2', name: 'codex-status', universe: UNIVERSE, live: 'dormant', status: '-', phase: 'done' },
  { id: 'a3', name: 'compaction', universe: UNIVERSE, live: 'alive', status: 'waiting', phase: '' },
  { id: 'a4', name: 'reviewer', universe: '/u/subverses/pr', live: 'alive', status: 'idle', phase: 'working' },
]
const KNOWN = { catalog: catalogRows(catalogEntries(JSON.parse(CATALOG))), agents: agentRows(AGENTS, 'self-id', UNIVERSE) }
const texts = (rows: readonly { text: string }[]) => rows.map((row) => row.text)

describe('reading the catalog and the agents', () => {
  test('only what mv2 command runs is offered, by its bare name, described by its kind', async () => {
    expect(catalogEntries(JSON.parse(CATALOG)).map((e) => `${e.kind}/${e.name}`))
      .toEqual(['skills/coordination', 'skills/mv2-help', 'commands/help', 'workflows/review'])
    // Anything else in the list is left out: other kinds, names that are not one word, missing fields.
    expect(catalogEntries([{ kind: 'commands', name: 'a b' }, { kind: 'commands' }, { name: 'x' }, null, 'commands/x',
                           { kind: 'commands', name: 'ok' }])).toEqual([{ kind: 'commands', name: 'ok', description: '' }])
    expect(catalogEntries({ entries: [] })).toEqual([])
    expect(KNOWN.catalog).toEqual([
      { text: 'coordination', description: 'skill · Spawn, inspect and communicate with agents.' },
      { text: 'mv2-help', description: 'skill · Explain mv2 capabilities.' },
      { text: 'help', description: 'command · Explain the current universe.' },
      { text: 'review', description: 'workflow · Review a change.' },
    ])
  })

  test('a name two kinds share, or one a subcommand would shadow, is written kind/name', async () => {
    const rows = catalogRows(catalogEntries(entries(['commands', 'review', 'A.'], ['workflows', 'review', 'B.'], ['commands', 'send', 'C.'], ['skills', 'inbox'])))
    expect(texts(rows)).toEqual(['commands/review', 'workflows/review', 'commands/send', 'skills/inbox'])
    expect(rows[3]?.description).toBe('skill')
  })

  test('agents mv2 send can reach: this universe, not this agent, one word each', async () => {
    expect(KNOWN.agents).toEqual([
      { text: 'mv2-lead', description: 'alive · idle · working' },
      { text: 'codex-status', description: 'dormant · done' },
      { text: 'compaction', description: 'alive · waiting' },
    ])
    expect(agentRows([{ id: 'x', name: 'two words', universe: UNIVERSE }, { id: 'y', name: 'a,b', universe: UNIVERSE },
                      { id: 'z', name: 7 }, null], undefined, UNIVERSE)).toEqual([])
    // list --json shows rows built from damaged records too; send can't reach them (Shao, a8925af).
    const orphan = '0f0e0d0c-0b0a-4908-8706-050403020100'
    expect(agentRows([{ id: orphan, name: orphan, harness: '', universe: UNIVERSE, damaged: { file: 'properties.json', reason: 'missing' } },
                      { id: 'w', name: 'worker', harness: 'claude', universe: UNIVERSE, damaged: { file: 'runtime.json', reason: 'torn' } },
                      { id: 'v', name: 'viewer', harness: 'claude', universe: UNIVERSE }], undefined, UNIVERSE))
      .toEqual([{ text: 'viewer', description: '' }])
    expect(agentRows({ agents: [] })).toEqual([])
  })

  // Core's rule: a retired agent reaches only its own successor, and is reached only by its own successor. An agent
  // offered against it is a send core refuses (reviewer-agy, 4 of 4).
  test("only the agents core lets this one message are offered, by core's rule for retirement", async () => {
    const retired = { at: '2026-12-06T00:00:00Z' }
    const me = (fields: object) => ({ id: 'self-id', name: 'me', universe: UNIVERSE, ...fields })
    const others = [{ id: 'p', name: 'old-me', universe: UNIVERSE, retired, successor: { id: 'self-id', name: 'me' } },
                    { id: 'q', name: 'gone', universe: UNIVERSE, retired, successor: { id: 'r', name: 'other' } },
                    { id: 'r', name: 'other', universe: UNIVERSE, retired: null, successor: null }]
    // Active: the active agents, and the retired ones whose successor it is.
    expect(texts(agentRows([me({ retired: null, successor: null }), ...others], 'self-id', UNIVERSE))).toEqual(['old-me', 'other'])
    // Retired: its successor alone, not the other active agents or its predecessors.
    expect(texts(agentRows([me({ retired, successor: { id: 'r', name: 'other' } }), ...others], 'self-id', UNIVERSE))).toEqual(['other'])
    // Retired, and its successor retired too: only if that one's successor is this agent.
    const theirs = (id: string) => ({ id: 'n', name: 'new-me', universe: UNIVERSE, retired, successor: { id, name: 'x' } })
    expect(texts(agentRows([me({ retired, successor: { id: 'n', name: 'new-me' } }), theirs('q')], 'self-id', UNIVERSE))).toEqual([])
    expect(texts(agentRows([me({ retired, successor: { id: 'n', name: 'new-me' } }), theirs('self-id')], 'self-id', UNIVERSE))).toEqual(['new-me'])
    // Retired with no successor: nobody. Active with a successor kept on record: that one counts for nothing.
    expect(texts(agentRows([me({ retired, successor: null }), ...others], 'self-id', UNIVERSE))).toEqual([])
    expect(texts(agentRows([me({ retired: null, successor: { id: 'n', name: 'new-me' } }), theirs('q')], 'self-id', UNIVERSE))).toEqual([])
    // Not knowing which agent it is: no retired agent.
    expect(texts(agentRows([{ id: 'g', name: 'ghost', universe: UNIVERSE, retired, successor: null }], undefined, UNIVERSE))).toEqual([])
  })

  // The typeahead asks mv2 list for LIST_FIELDS alone: a field agentRows starts reading that isn't asked
  // for silently drops out of every description, and asking for a usage field brings back the 11 s read.
  test('the agent rows read nothing the listing is not asked for', async () => {
    const asked = new Set(LIST_FIELDS.split(','))
    const full = [{ id: 'a', name: 'alpha', universe: UNIVERSE, live: 'alive', status: 'working', phase: 'done',
                    harness: 'claude', summary: 'busy', usage: { tokens: 1 }, tokens: 1, retired: null, successor: null,
                    succeeds: [{ id: 'c', name: 'gamma' }] },  // succeeds isn't asked for: a successor names its predecessor
                  { id: 'b', name: 'beta', universe: UNIVERSE, live: 'dormant', damaged: { file: 'runtime.json', reason: 'torn' } },
                  { id: 'c', name: 'gamma', universe: UNIVERSE, retired: { at: 't' }, successor: { id: 'a', name: 'alpha' } },
                  { id: 'd', name: 'delta', universe: UNIVERSE, retired: { at: 't' }, successor: null }]
    const trimmed = full.map((row) => Object.fromEntries(Object.entries(row).filter(([key]) => asked.has(key))))
    expect(agentRows(trimmed, 'a', UNIVERSE)).toEqual(agentRows(full, 'a', UNIVERSE))
    expect(texts(agentRows(full, 'a', UNIVERSE))).toEqual(['gamma'])  // its predecessor, not the other retired one
    expect([...asked].some((key) => ['usage', 'tokens', 'usage_detail'].includes(key))).toBe(false)
  })
})

describe('which rows each position offers', () => {
  test('the first word: subcommands and catalog entries, by prefix, any case', async () => {
    expect(texts(suggest('/multiverse ', 's', KNOWN))).toEqual(['send '])
    expect(suggest('/multiverse ', 'se', KNOWN)[0]).toEqual({ text: 'send ', label: 'send', description: 'message an agent, as this agent' })
    expect(texts(suggest('/multiverse ', 'H', KNOWN))).toEqual(['help'])
    expect(texts(suggest('/multiverse  \t', 'i', KNOWN))).toEqual(['inbox'])
    expect(texts(suggest('/multiverse ', 'mv', KNOWN))).toEqual(['mv2-help'])
    // A kind/name row also matches by its name.
    const shared = { catalog: catalogRows(catalogEntries(entries(['commands', 'review', 'A.'], ['workflows', 'review', 'B.']))), agents: [] }
    expect(texts(suggest('/multiverse ', 're', shared))).toEqual(['commands/review', 'workflows/review'])
  })

  test('after send: recipients, with a space after; a comma list completes its last name', async () => {
    expect(suggest('/multiverse send ', 'c', KNOWN)).toEqual([
      { text: 'codex-status ', label: 'codex-status', description: 'dormant · done' },
      { text: 'compaction ', label: 'compaction', description: 'alive · waiting' },
    ])
    expect(texts(suggest('/multiverse send ', 'mv2-lead,co', KNOWN))).toEqual(['mv2-lead,codex-status ', 'mv2-lead,compaction '])
    expect(texts(suggest('/multiverse send ', 'compaction,', KNOWN))).toEqual(['compaction,mv2-lead ', 'compaction,codex-status '])
    expect(suggest('/multiverse send ', 'claude', KNOWN)).toEqual([])  // this agent itself
  })

  test('nothing for free arguments, a message, another command or text before the command', async () => {
    expect(suggest('/multiverse review ', 'x', KNOWN)).toEqual([])
    expect(suggest('/multiverse send mv2-lead ', 'he', KNOWN)).toEqual([])
    expect(suggest('/multiverse list ', 'i', KNOWN)).toEqual([])
    expect(suggest('/model ', 's', KNOWN)).toEqual([])
    expect(suggest('please run /multiverse ', 's', KNOWN)).toEqual([])
    expect(suggest('', '/multiverse', KNOWN)).toEqual([])
  })
})

type Reply = { exitCode?: number; stdout?: string; throws?: boolean; waitMs?: number }

function world(on: On, reply: (argv: readonly string[]) => Reply, env: Record<string, string> = {}) {
  mock.env(on, { MV2_CLI: '/mv2', MV2_AGENT_ID: 'self-id', MV2_UNIVERSE: UNIVERSE, ...env })
  const clock = mock.clock(on)
  const runs: string[] = []
  on('process.run', async ($, e) => {
    runs.push(e.argv.slice(1).join(' '))
    const answer = reply(e.argv)
    if (answer.waitMs) await clock.sleep(answer.waitMs)
    if (answer.throws) throw new Error('timed out')
    return { value: { exitCode: answer.exitCode ?? 0, stdout: answer.stdout ?? '', stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  // The engine's own rows, which the plugin's join after.
  on('prompt.autocomplete', async () => ({ suggestions: [{ text: 'engine-row' }] }))
  return { clock, runs }
}

const healthy = (argv: readonly string[]): Reply =>
  argv[1] === 'catalog' ? { stdout: CATALOG } : { stdout: JSON.stringify(AGENTS) }
// mv2 is asked for JSON both times.
const ASKED = ['catalog --json', `list --json --retired --columns ${LIST_FIELDS}`]

type Autocomplete = (input: PromptAutocompleteInput) => Promise<PromptAutocompleteResult>

// What the prompt box asks when the person has typed `text`, the cursor at its end. The test kit
// raises the event as `$.prompt.autocomplete`, which Claude Code 2.1.292's typings leave out of `$`.
function ask($: unknown, text: string) {
  const token = /\S+$/.exec(text)?.[0] ?? ''
  const autocomplete = ($ as { prompt: { autocomplete: Autocomplete } }).prompt.autocomplete
  return autocomplete({ text, cursor: text.length, token, start: text.length - token.length })
    .then((result) => texts(result.suggestions))
}

describe('reading in the background', () => {
  test('typing the command reads ahead; the words after it are then offered beneath the engine rows', async ($, on) => {
    const w = world(on, healthy)
    expect(await ask($, '/mu')).toEqual(['engine-row'])
    await w.clock.settle()
    expect(w.runs.sort()).toEqual(ASKED)
    expect(await ask($, '/multiverse h')).toEqual(['engine-row', 'help'])
    expect(await ask($, '/multiverse send m')).toEqual(['engine-row', 'mv2-lead '])
  })

  // On a busy machine two mv2 starts took longer than the first query's wait, and it showed nothing.
  test("a session's start reads ahead, so the first query never waits, and a turn's end then reads nothing more", async ($, on) => {
    const w = world(on, (argv) => ({ ...healthy(argv), waitMs: 2000 }))
    on('session.start', async ($, e) => ({ cwd: e.cwd }))
    on('turn.complete', async ($, e) => ({ text: e.answer }))
    await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
    await w.clock.settle()
    expect(w.runs.sort()).toEqual(ASKED)
    await w.clock.advance(2000)
    expect(await ask($, '/multiverse h')).toEqual(['engine-row', 'help'])  // at once, from what is kept
    await $.turn.complete({ turnId: 't1', answer: '', durationMs: 1, isAborted: false, reason: 'answer' })
    await w.clock.settle()
    expect(w.runs.length).toBe(2)
  })

  test("a turn's end reads ahead when nothing is kept, as after a reload, and returns before the reads end", async ($, on) => {
    const w = world(on, (argv) => ({ ...healthy(argv), waitMs: 2000 }))
    on('turn.complete', async ($, e) => ({ text: e.answer }))
    let returned = false
    const done = $.turn.complete({ turnId: 't0', answer: '', durationMs: 1, isAborted: false, reason: 'answer' })
      .then(() => { returned = true })
    await w.clock.settle()
    expect(w.runs.sort()).toEqual(ASKED)
    expect(returned).toBe(true)  // the reads still have 2 s to go
    await w.clock.advance(2000)
    await done
  })

  test('kept for a few seconds and answered at once, then read again', async ($, on) => {
    const w = world(on, healthy)
    await ask($, '/mul')
    await w.clock.settle()
    await ask($, '/multiverse h')
    await w.clock.advance(4000)
    await ask($, '/multiverse he')
    expect(w.runs.length).toBe(2)  // still fresh: no new read
    await w.clock.advance(2000)
    expect(await ask($, '/multiverse he')).toEqual(['engine-row', 'help'])  // answered from the read it started
    await w.clock.settle()
    expect(w.runs.length).toBe(4)  // and read again, once each
  })

  // After a pause the first query answered from rows kept since before it: an agent started since showed only after
  // another key (qa-claude's PF-1), and a retired agent or an old name was offered (PR2-1, 3 of 3).
  test("past the command's name, a query waits for the read its old rows started; fresh rows answer at once", async ($, on) => {
    const agents: Record<string, unknown>[] = [...AGENTS]
    const w = world(on, (argv) => ({ stdout: argv[1] === 'catalog' ? CATALOG : JSON.stringify(agents), waitMs: 1000 }))
    await ask($, '/mul')
    await w.clock.advance(1000)
    await w.clock.settle()
    // Since then: mv2-lead renamed, compaction retired, zed started.
    agents[1] = { ...agents[1], name: 'lead-two' }
    agents[3] = { ...agents[3], retired: { at: 't' }, successor: null }
    agents.push({ id: 'a5', name: 'zed', universe: UNIVERSE, live: 'alive', status: 'idle', phase: 'working' })
    await w.clock.advance(6000)
    let late: string[] | undefined
    const waiting = ask($, '/multiverse send m').then((rows) => { late = rows })
    await w.clock.settle()
    expect(late).toBeUndefined()  // the kept rows still offer mv2-lead: waiting on the read they started
    await w.clock.advance(1000)
    await waiting
    expect(late).toEqual(['engine-row'])  // no agent named m... now
    for (const [query, rows] of [['/multiverse send l', ['engine-row', 'lead-two ']], ['/multiverse send c', ['engine-row', 'codex-status ']],
                                 ['/multiverse send z', ['engine-row', 'zed ']]] as const) {
      let quick: string[] | undefined
      const answered = ask($, query).then((found) => { quick = found })
      await w.clock.settle()
      expect(quick).toEqual([...rows])  // fresh: at once, and as they are now
      await answered
    }
  })

  // The first query past the command's name answers with the first read's rows: answered at once, its rows were never
  // drawn until another key (qa-claude, 4 of 4: a pasted prefix showed nothing). Bounded, so a stuck read can't hold it.
  test('the first query waits for the first read; a slow one is bounded; a read under way is not started twice', async ($, on) => {
    const w = world(on, (argv) => ({ ...healthy(argv), waitMs: 2000 }))
    expect(await ask($, '/multi')).toEqual(['engine-row'])  // reading ahead: nothing to offer yet, no wait
    const first = ask($, '/multiverse h')
    await w.clock.advance(2000)
    expect(await first).toEqual(['engine-row', 'help'])  // the first read's rows, with no further key
    expect(w.runs.length).toBe(2)
  })

  test('a stuck first read holds the first answer only up to its bound, and is not started twice', async ($, on) => {
    const w = world(on, (argv) => ({ ...healthy(argv), waitMs: 10000 }))
    expect(await ask($, '/multi')).toEqual(['engine-row'])
    const bounded = ask($, '/multiverse h')
    await w.clock.advance(3000)
    expect(await bounded).toEqual(['engine-row'])  // the bound, not the read, ended the wait
    await w.clock.advance(7000)
    expect(await ask($, '/multiverse he')).toEqual(['engine-row', 'help'])  // the read landed: kept now
    expect(w.runs.length).toBe(2)  // one read of each kind, never started twice
  })

  test('a failed or broken read offers no rows, never an error', async ($, on) => {
    let mode = 'exit'
    const w = world(on, (argv) => mode === 'exit' ? { exitCode: 1 } : mode === 'throw' ? { throws: true }
      : argv[1] === 'catalog' ? { stdout: 'not a catalog' } : { stdout: '{not json' })
    for (mode of ['exit', 'throw', 'garbage']) {
      await w.clock.advance(6000)
      await ask($, '/multiverse h')
      await w.clock.settle()
      expect(await ask($, '/multiverse h')).toEqual(['engine-row'])
      expect(await ask($, '/multiverse send m')).toEqual(['engine-row'])
    }
    expect(w.runs.length).toBe(6)
  })

  test('nothing is read for other prompts, or outside a Multiverse session', async ($, on) => {
    const w = world(on, healthy)
    for (const text of ['hello', '/model s', '/m', 'look at /multiverse h']) expect(await ask($, text)).toEqual(['engine-row'])
    await w.clock.settle()
    expect(w.runs).toEqual([])
  })

  test('without MV2_CLI nothing is read and nothing is added', async ($, on) => {
    const w = world(on, healthy, { MV2_CLI: '' })
    expect(await ask($, '/multiverse h')).toEqual(['engine-row'])
    await w.clock.settle()
    expect(w.runs).toEqual([])
  })
})
