// The prompts an agent waits on, for mv2 to read and answer (mv2 answer; a plugin's agent.answer_prompt).
//
// Claude runs classic.PermissionRequest beside its own dialog, and whichever answers first wins. Once the rest of
// the hook chain has left the prompt undecided, the mod publishes it as claude-prompts/<id>.json in the agent's
// folder, with the choices it can return, and holds the hook in $.process.run waits: time in a `$` call isn't the
// hook's own budget, and Esc ends the wait with the dispatch. Core writes the answer once, as prompts/<id>.answer.json
// (its own folder, which it also cleans); the hook, still holding that prompt, first takes the file by renaming it
// (core proves an answer was never taken by winning its own unlink of that name, so a copy read before a failed
// take is never acted on), then checks the answer against what it published and returns its decision. Whatever ends a prompt writes <id>.end.json first and then removes the
// published file: "sent" (mv2's answer went to Claude, whose stored rows say whether it took), "refused" (left to
// the person) or "closed" with the cause. An answer for a prompt no hook holds any more is never read.
import type { EngineInterface } from 'claude-code'
import { PRUNE_EVERY, prune, remove } from './prune'

export const FOLDER = 'claude-prompts'
const SCHEMA = 1
// A wait looks for the answer and the prompt's own file every 0.2 s for a minute; the hook then looks again. On a busy
// machine those pauses run long, so a wait is stopped at WAIT_LIMIT_MS, and the hook looks again then too.
const WAIT_LIMIT_MS = 75000
const WAITER = 'i=0; while [ $i -lt 300 ]; do [ -f "$1" ] && exit 0; [ -f "$2" ] || exit 2; sleep 0.2; i=$((i+1)); done; exit 1'
const DETAIL_LIMIT = 65536
// A text of the call's input keeps its first TEXT_LIMIT characters (mv2 cuts it to 64 KiB of UTF-8), and the whole
// input, once its texts are cut, INPUT_LIMIT; past that only a preview is kept. mv2 reads a record up to 1 MiB.
const TEXT_LIMIT = 65536
const INPUT_LIMIT = 512 * 1024
// End records answer outcomes, a late answer's "already answered" included: they are kept as prune.ts keeps the
// mod's records (core keeps its own record of every outcome it settled).
const END_RECORD = /^[0-9a-f-]{36}\.end\.json$/
const ANSWER_LIMIT = 1048576
// A suggestion with one of these destinations also changes the person's saved settings: a person's answer only.
const SAVED = new Set(['userSettings', 'projectSettings', 'localSettings'])
const SCOPES: Record<string, string> = {
  session: 'for this session', cliArg: 'for this session', localSettings: 'saved to your local project settings',
  projectSettings: 'saved to your project settings', userSettings: 'saved to your user settings',
}

// `meaning`: what the choice does, from core's set (harnesses/types.py PromptChoiceMeaning); 'other' brings its own
// `short` label (core fills the rest). Left out where no meaning fits without misleading.
type Choice = { id: string; label: string; saves_rule: boolean; takes_message: boolean; meaning?: string; short?: string }
type Question = { id: string; header: string; question: string; options: [string, string][]; multiple: boolean;
  free_text: boolean }
type Decision = Record<string, unknown>

type Open = {
  id: string
  folder: string
  answer: string                     // core's answer file for it
  launch?: string
  session?: string
  toolUseId?: string
  transcript?: { path: string; offset: number }   // where its call's rows will be stored
  key?: string                       // its entry in the mod's waiting map
  kind: string
  tool?: string                      // the call's tool: whether a mode change can be read as the person's choice
  subagent?: string                  // a subagent's prompt: its agent, whose own transcript holds the call's rows,
  subagentOffset?: number            // and how much of that transcript there was as it asked
  input: Record<string, unknown>     // the call's whole input: an answer to questions or a plan rewrites it
  decisions: Map<string, Decision>   // what each offered choice returns
  saves: Set<string>
  questions: Question[]
  choices: Choice[]                  // as published: the end record keeps them, so a person-first outcome can say
                                     // which offered labels the person picked (never the call's input)
  modes: Record<string, string>      // the mode each offered choice switches to, for one from a setMode suggestion
  modeBefore?: string                // the session's permission mode as it asked, and once an allowed call ran:
  modeAfter?: string                 // Claude stores several of its own dialog's allows alike, and these tell them
  written?: Record<string, unknown>  // its end record as written, for adding the mode after to it
  ended?: Promise<void>
  opened?: boolean                   // its open went to core, so its end goes too
  closing?: Record<string, unknown>  // its end, kept for an open queued after it (it ended while being published)
}

const open = new Map<string, Open>()
// Ended prompts by their call, for a mode Claude reports after the end was written (a call drawing its progress ends
// its prompt as it starts running). The last few only: the mode comes as the call ends.
const endedCalls = new Map<string, Open>()
const ENDED_CALLS = 64
let endsSincePrune = 0

// Each prompt's open and end, for core's event journal, in the order the mod saw them, until a status report carries
// them (index.ts reports them: after a publish, a hold, a close or a sweep). The open is queued once the prompt is
// published, so it can be listed; the end as it is decided, before the caller drops its wait, so the end goes in or
// before the report that ends it. Metadata only, and only for this launch's prompts.
export type Transition = { session: string; event: Record<string, unknown> }
export const transitions: Transition[] = []

function transition(session: string | undefined, event: Record<string, unknown>) {
  if (session === undefined) return  // core takes no edge without its conversation; its own reads still list the prompt
  transitions.push({ session, event })
}

// Its open, once its file is written; and its end at once if something ended it while the write was under way (a
// turn end, an Esc), which queued no end for an open not yet sent.
function opened(prompt: Open) {
  prompt.opened = true
  transition(prompt.session, { type: 'opened', id: prompt.id, kind: prompt.kind, requires_waiting: true })
  if (prompt.closing !== undefined) transition(prompt.session, prompt.closing)
}

// The state and cause prompt_result gives from the end record alone, as the adapter's prompt_settled maps it without
// what Claude stored: closing never reads a transcript, and core puts its own record's state on an answer it sent.
// A person's close other than a form's (whose action is its answer) is choice_pending: their allowed call is running,
// and what they chose is read from its result once Claude stores it.
export function closedOutcome(record: { how?: unknown; cause?: unknown }, kind?: string): { state: string; cause: string | null } {
  if (record.how === 'sent') return { state: 'submitted', cause: null }
  if (record.how === 'refused') return { state: 'refused', cause: 'invalid_answer' }
  if (record.cause === 'person') return { state: 'person', cause: kind === 'form' ? 'person' : 'choice_pending' }
  if (record.cause === 'interrupted' || record.cause === 'turn_ended' || record.cause === 'stopped') return { state: 'gone', cause: record.cause }
  return { state: 'gone', cause: 'closed' }
}
const instance = newId()
let version: string | undefined

function newId(): string {
  const random = (globalThis as { crypto?: { randomUUID?: () => string } }).crypto?.randomUUID
  if (random !== undefined) return random.call((globalThis as { crypto: unknown }).crypto)
  const part = () => Math.floor(Math.random() * 0x100000000).toString(16).padStart(8, '0')
  return `${part()}-${part().slice(0, 4)}-4${part().slice(0, 3)}-a${part().slice(0, 3)}-${part()}${part().slice(0, 4)}`
}

function preview(value: unknown): unknown {
  const text = JSON.stringify(value ?? null)
  return text.length <= DETAIL_LIMIT ? value : { truncated: true, preview: text.slice(0, DETAIL_LIMIT) }
}

// The call's input with each text cut to TEXT_LIMIT characters, and each cut's place (`content`, `edits[1].old_string`)
// with its whole length in characters, so mv2 can show what a permission would allow and say what was cut.
function bounded(value: unknown): { input: unknown; cut: Record<string, number> | null } {
  const cut: Record<string, number> = {}
  const walk = (item: unknown, path: string): unknown => {
    if (typeof item === 'string') {
      if (item.length <= TEXT_LIMIT) return item  // UTF-16 units: never fewer than its characters
      let points = 0, offset = 0, at = -1
      for (const char of item) {
        if (points === TEXT_LIMIT) at = offset
        points += 1
        offset += char.length
      }
      if (at < 0) return item
      cut[path] = points
      return item.slice(0, at)
    }
    if (Array.isArray(item)) return item.map((child, index) => walk(child, `${path}[${index}]`))
    if (item !== null && typeof item === 'object') {
      return Object.fromEntries(Object.entries(item).map(([key, child]) => [key, walk(child, path ? `${path}.${key}` : key)]))
    }
    return item
  }
  const input = walk(value ?? null, '')
  const text = JSON.stringify(input)
  // A preview is no input: without a cut, mv2 builds no request from it.
  return text.length <= INPUT_LIMIT ? { input, cut } : { input: { truncated: true, preview: text.slice(0, DETAIL_LIMIT) }, cut: null }
}

function line(text: unknown, limit = 200): string {
  const first = typeof text === 'string' ? text.trim().split('\n')[0] ?? '' : ''
  return first.length > limit ? `${first.slice(0, limit - 1)}…` : first
}

function summary(tool: string, input: Record<string, unknown>): string {
  if (tool === 'Bash') return line(input.command) || 'Run a command'
  for (const key of ['file_path', 'notebook_path', 'path', 'url', 'query', 'pattern']) {
    if (typeof input[key] === 'string') return `${tool} ${line(input[key])}`
  }
  return tool
}

// What a suggestion does, in mv2's words (never claimed to be the dialog's label).
function describe(s: Record<string, unknown>): string {
  const scope = SCOPES[String(s.destination)] ?? `in ${String(s.destination)}`
  const rules = Array.isArray(s.rules)
    ? s.rules.map((r: { toolName?: string; ruleContent?: string }) => r.ruleContent ? `${r.toolName}(${r.ruleContent})` : String(r.toolName)).join(', ')
    : ''
  const dirs = Array.isArray(s.directories) ? s.directories.join(', ') : ''
  if (s.type === 'addRules' && s.behavior === 'allow') return `Allow, and also allow ${rules}, ${scope}`
  if (s.type === 'addDirectories') return `Allow, and allow access to ${dirs}, ${scope}`
  if (s.type === 'setMode') return `Allow, and switch to ${String(s.mode)} mode, ${scope}`
  return `Allow, and ${String(s.type)} ${rules || dirs}, ${scope}`.replace(/ +,/, ',')
}

// A suggestion choice allows this call and applies one of Claude's suggestions. An allow rule or a directory allows
// the same again (for the session, or always when saved); a mode switch (acceptEdits, say) or another change of the
// rules does more than that, so it is 'other' with its own short label, saved or not ('other' may save; only the named
// meanings are tied to saves_rule).
const MODES: Record<string, string> = { acceptEdits: 'Allow, accept edits', bypassPermissions: 'Allow, bypass all',
  plan: 'Allow, plan mode', default: 'Allow, default mode', dontAsk: "Allow, don't ask" }

export function suggestionMeaning(s: Record<string, unknown>, saved: boolean): { meaning?: string; short?: string } {
  if ((s.type === 'addRules' && s.behavior === 'allow') || s.type === 'addDirectories') return { meaning: saved ? 'allow_always' : 'allow_session' }
  if (s.type === 'setMode') return { meaning: 'other', short: MODES[String(s.mode)] ?? 'Allow, set mode' }
  return { meaning: 'other', short: 'Allow, change rules' }
}

function permission(suggestions: unknown, plan: boolean) {
  const choices: Choice[] = []
  const decisions = new Map<string, Decision>()
  const saves = new Set<string>()
  const modes: Record<string, string> = {}
  const add = (choice: Choice, decision: Decision) => { choices.push(choice); decisions.set(choice.id, decision); if (choice.saves_rule) saves.add(choice.id) }
  if (plan) {
    add({ id: 'allow', label: 'Approve the plan; edits are then asked for', saves_rule: false, takes_message: false, meaning: 'approve_plan' },
      { behavior: 'allow' })
    add({ id: 'deny', label: 'Keep planning, with your feedback', saves_rule: false, takes_message: true, meaning: 'keep_planning' },
      { behavior: 'deny' })
    return { choices, decisions, saves, modes }
  }
  add({ id: 'allow', label: 'Allow once', saves_rule: false, takes_message: false, meaning: 'allow' }, { behavior: 'allow' })
  const seen = new Map<string, number>()
  for (const s of Array.isArray(suggestions) ? suggestions : []) {
    if (s === null || typeof s !== 'object') continue
    const saved = SAVED.has(String((s as { destination?: unknown }).destination))
    const base = saved ? 'allow_always' : 'allow_session'
    const n = (seen.get(base) ?? 0) + 1
    seen.set(base, n)
    const id = n === 1 ? base : `${base}_${n}`
    add({ id, label: describe(s as Record<string, unknown>), saves_rule: saved, takes_message: false,
      ...suggestionMeaning(s as Record<string, unknown>, saved) }, { behavior: 'allow', updatedPermissions: [s] })
    const mode = (s as { type?: unknown; mode?: unknown })
    if (mode.type === 'setMode' && typeof mode.mode === 'string') modes[id] = mode.mode
  }
  // No "deny and stop the turn" (interrupt): Claude stores it exactly as the person's No or Esc, with no decision
  // row, so mv2 could never tell whose answer took.
  add({ id: 'deny', label: 'Deny; the agent carries on', saves_rule: false, takes_message: true, meaning: 'deny' }, { behavior: 'deny' })
  return { choices, decisions, saves, modes }
}

function questions(input: Record<string, unknown>): Question[] {
  const list = Array.isArray(input.questions) ? input.questions : []
  return list.filter((q) => q !== null && typeof q === 'object').map((q: Record<string, unknown>) => ({
    id: String(q.question ?? ''),
    header: typeof q.header === 'string' ? q.header : '',
    question: String(q.question ?? ''),
    options: (Array.isArray(q.options) ? q.options : []).map((o: { label?: unknown; description?: unknown }) =>
      [String(o?.label ?? ''), typeof o?.description === 'string' ? o.description : ''] as [string, string]),
    multiple: q.multiSelect === true,
    free_text: true,
  }))
}

async function now($: EngineInterface): Promise<string> {
  return new Date(await $.clock.now()).toISOString()
}

// End a prompt once: its end record first, then its files, so a reader never finds neither.
function end($: EngineInterface, prompt: Open, record: Record<string, unknown>): Promise<void> {
  if (prompt.ended !== undefined) return prompt.ended
  if (open.get(prompt.id) === prompt) open.delete(prompt.id)
  if (prompt.toolUseId !== undefined) {
    endedCalls.set(prompt.toolUseId, prompt)
    for (const key of endedCalls.keys()) { if (endedCalls.size <= ENDED_CALLS) break; endedCalls.delete(key) }
  }
  // Now, before the caller drops its wait: the end goes in or before the status report that ends it.
  prompt.closing = { type: 'closed', id: prompt.id, kind: prompt.kind, ...closedOutcome(record, prompt.kind) }
  if (prompt.opened) transition(prompt.session, prompt.closing)
  const base = `${prompt.folder}/${prompt.id}`
  prompt.ended = (async () => {
    try {
      // The call and where its rows go: how mv2 reads from Claude's own record whose answer took.
      // Its launch and conversation: core proves a prompt closed from this record alone (metadata only), for these.
      const written = { schema: SCHEMA, id: prompt.id, kind: prompt.kind,
        launch: prompt.launch ?? null, session: prompt.session ?? null, tool_use_id: prompt.toolUseId ?? null, tool: prompt.tool ?? null,
        subagent: prompt.subagent ?? null, subagent_offset: prompt.subagentOffset ?? null,
        transcript: prompt.transcript ?? null, choices: prompt.choices,
        questions: prompt.questions, modes: prompt.modes, mode_before: prompt.modeBefore ?? null, mode_after: prompt.modeAfter ?? null,
        ...record, at: await now($) }
      await $.fs.write(`${base}.end.json`, JSON.stringify(written))
      prompt.written = written
    } catch { /* the prompt's own file still goes: its absence is the end */ }
    await remove($, [`${base}.json`])
    endsSincePrune += 1
    if (endsSincePrune >= PRUNE_EVERY) {
      endsSincePrune = 0
      await prune($, prompt.folder, END_RECORD)
    }
  })()
  return prompt.ended
}

// Calls and turns that ended close the prompts that belonged to them; `facts` adds what Claude told of the end (a
// form's action).
export function closeKeys($: EngineInterface, keys: string[], cause: string, facts: Record<string, unknown> = {}) {
  for (const prompt of [...open.values()]) if (prompt.key !== undefined && keys.includes(prompt.key)) void end($, prompt, { how: 'closed', cause, ...facts })
}

// classic.PostToolUse: the session's permission mode once an allowed call has run. Claude stores its own dialog's
// allows alike (a plan's manual and auto-mode approval, a mode switch beside a rule), so which one the person chose
// shows only in this. An end not yet written takes it; one already written (a call drawing its progress ended its
// prompt as it started) is replaced whole, through a file of its own and a rename. The hook waits for that, so the
// mode is in before Claude stores the call's result, the row a person's answer is read from.
export async function observedMode($: EngineInterface, toolUseId: unknown, mode: unknown) {
  if (typeof toolUseId !== 'string' || typeof mode !== 'string') return
  const prompt = [...open.values()].find((p) => p.toolUseId === toolUseId) ?? endedCalls.get(toolUseId)
  if (prompt === undefined || prompt.modeAfter !== undefined) return
  prompt.modeAfter = mode
  if (prompt.ended === undefined) return
  await prompt.ended
  if (prompt.written === undefined) return
  const base = `${prompt.folder}/${prompt.id}`
  let moved = false
  try {
    await $.fs.write(`${base}.end.part`, JSON.stringify({ ...prompt.written, mode_after: mode }))
    moved = (await $.process.run(['mv', `${base}.end.part`, `${base}.end.json`], { timeoutMs: 10000 })).exitCode === 0
  } catch { /* the end stays as written */ }
  if (moved) prompt.written = { ...prompt.written, mode_after: mode }
  else await remove($, [`${base}.end.part`])  // which allow the person chose is then unknown
}

// `mainOnly`: a main turn ended. A subagent may run on in the background with its own prompt still in the terminal,
// which its call's end closes.
export function closeAll($: EngineInterface, cause: string, mainOnly = false) {
  for (const prompt of [...open.values()]) if (!mainOnly || prompt.subagent === undefined) void end($, prompt, { how: 'closed', cause })
}

// classic.SubagentStop: a subagent that stopped has no dialog left, so its open prompts close. Its call's end closes
// one already (an Esc on its dialog, or a stop by Ctrl+F twice, ends the call); this covers a stop that doesn't.
export function closeSubagent($: EngineInterface, agent: string): string[] {
  const closed = [...open.values()].filter((prompt) => prompt.subagent === agent)
  for (const prompt of closed) void end($, prompt, { how: 'closed', cause: 'stopped' })
  return closed.map((prompt) => prompt.key).filter((key): key is string => key !== undefined)  // their waiting keys
}

// The waiting keys of open subagents' prompts, which a main turn's end leaves open.
export function subagentKeys(): Set<string> {
  return new Set([...open.values()].filter((p) => p.subagent !== undefined && p.key !== undefined).map((p) => p.key as string))
}

// Claude gives a hook's deny message to the model as the call's bare result, with nothing saying who wrote it, and
// Haiku took a bare one for an error. So it says who answered, from core's `caller` ("the user", the model's word
// for the person, or the plugin by name), and that the message is their answer; a deny with none still says so.
// An answer without a readable caller says only that it came through mv2.
const PLUGIN_NAME = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/

function denial(kind: string, message: string | undefined, caller: unknown): string {
  const said = message === undefined ? '.' : `: ${message}`
  const c = caller !== null && typeof caller === 'object' ? caller as { kind?: unknown; name?: unknown } : {}
  const plugin = c.kind === 'plugin' && typeof c.name === 'string' && PLUGIN_NAME.test(c.name) ? c.name : undefined
  if (kind === 'plan') {
    if (plugin !== undefined) return `The plugin ${plugin}, answering for the user through mv2, wants you to keep planning${said}`
    if (c.kind === 'person') return `The user wants you to keep planning, answering through mv2${said}`
    return `You were asked through mv2 to keep planning${said}`
  }
  if (plugin !== undefined) return `The plugin ${plugin}, answering for the user through mv2, declined this tool use${said}`
  if (c.kind === 'person') return `The user declined this tool use through mv2${said}`
  return `This tool use was declined through mv2${said}`
}

// The answer, checked against what this hook published; undefined with a reason when it doesn't fit.
function decision(prompt: Open, answer: Record<string, unknown>): { decision?: Decision; reason?: string; saved?: boolean } {
  if (answer.schema !== SCHEMA || answer.id !== prompt.id || answer.launch_id !== (prompt.launch ?? null)
      || answer.native_id !== (prompt.session ?? null)) return { reason: 'The answer names another prompt' }
  const message = typeof answer.message === 'string' && answer.message.trim() ? answer.message : undefined
  if (prompt.kind === 'question') {
    const given = answer.answers
    if (given === null || typeof given !== 'object' || Array.isArray(given)) return { reason: 'The answer gives no answers to the questions' }
    const answers: Record<string, string> = {}
    for (const q of prompt.questions) {
      const labels = (given as Record<string, unknown>)[q.id]
      if (!Array.isArray(labels) || labels.length === 0 || !labels.every((l) => typeof l === 'string' && l.trim())) {
        return { reason: 'Every question needs an answer' }
      }
      if (!q.multiple && labels.length > 1) return { reason: 'A question that takes one answer was given several' }
      answers[q.id] = labels.join(', ')
    }
    if (Object.keys(given).some((k) => !prompt.questions.some((q) => q.id === k))) return { reason: 'The answer names a question this prompt does not ask' }
    return { decision: { behavior: 'allow', updatedInput: { ...prompt.input, answers } }, saved: false }
  }
  const choice = typeof answer.choice === 'string' ? answer.choice : ''
  const base = prompt.decisions.get(choice)
  if (base === undefined) return { reason: 'That choice is not offered for this prompt' }
  if (prompt.saves.has(choice) && answer.allow_rule !== true) return { reason: "Only the person can choose a rule saved to their settings" }
  if (prompt.kind === 'plan' && base.behavior === 'allow') return { decision: { behavior: 'allow', updatedInput: prompt.input }, saved: false }
  if (base.behavior === 'deny') return { decision: { ...base, message: denial(prompt.kind, message, answer.caller) }, saved: false }
  return { decision: base, saved: prompt.saves.has(choice) }
}

// Take core's answer file by renaming it; false when core removed it first (it had proved the prompt's launch or
// conversation ended): then nothing from it is ever acted on.
async function claim($: EngineInterface, file: string, taken: string): Promise<boolean> {
  try { return (await $.process.run(['mv', file, taken], { timeoutMs: 10000 })).exitCode === 0 } catch { return false }
}

async function take($: EngineInterface, prompt: Open, file: string): Promise<Decision | undefined | 'lost'> {
  const taken = `${file.replace(/\.answer\.json$/, '')}.answer.taken.json`
  if (!await claim($, file, taken)) return 'lost'
  let answer: Record<string, unknown> | undefined
  try {
    const text = await $.fs.read(taken)
    if (typeof text === 'string' && text.length <= ANSWER_LIMIT) answer = JSON.parse(text)
  } catch { /* unreadable: refused below */ }
  await remove($, [taken])
  // Closed while the answer was being read: it is never applied.
  if (open.get(prompt.id) !== prompt) return undefined
  const checked = answer === undefined ? { reason: 'The answer could not be read' } : decision(prompt, answer)
  if (checked.decision === undefined) {
    await end($, prompt, { how: 'refused', reason: checked.reason })
    return undefined
  }
  await end($, prompt, { how: 'sent', choice: typeof answer?.choice === 'string' ? answer.choice : null, saved_rule: checked.saved === true })
  return checked.decision
}

async function wait($: EngineInterface, prompt: Open, signal: AbortSignal | undefined): Promise<Decision | undefined> {
  const base = `${prompt.folder}/${prompt.id}`
  while (open.get(prompt.id) === prompt) {
    let code: number
    const began = await $.clock.now()
    try {
      code = (await $.process.run(['/bin/sh', '-c', WAITER, 'sh', prompt.answer, `${base}.json`], { timeoutMs: WAIT_LIMIT_MS })).exitCode
    } catch {
      // Claude ends a wait at its limit with an error too, as an Esc does: the dialog is still open, so hold it again.
      if (!signal?.aborted && await $.clock.now() - began >= WAIT_LIMIT_MS) continue
      // Esc ends the hook's dispatch and kills its wait: nothing is shown for it.
      await end($, prompt, { how: 'closed', cause: 'interrupted' })
      return undefined
    }
    if (signal?.aborted) {
      await end($, prompt, { how: 'closed', cause: 'interrupted' })
      return undefined
    }
    if (code === 0) {
      const decided = await take($, prompt, prompt.answer)
      if (decided !== 'lost') return decided
      continue  // core removed the answer first: keep holding the prompt for the person
    }
    // The prompt's file is gone and nothing here closed it: a newer mod took over this session's prompts.
    if (code === 2 && open.get(prompt.id) === prompt) {
      await end($, prompt, { how: 'closed', cause: 'stopped' })
      return undefined
    }
  }
  return undefined
}

type Link = { toolUseId?: string; key: string; reason?: string }

// classic.PermissionRequest: publish the prompt and hold it until mv2 answers or it closes.
export async function hold<R extends object>($: EngineInterface, e: { tool_name: string; tool_input: unknown;
  permission_suggestions?: unknown; permission_mode?: string; agent_id?: string; session_id?: string; transcript_path?: string; cwd?: string },
  below: R, link: Link, signal: AbortSignal | undefined, published: () => void): Promise<R> {
  const agentFolder = await $.env.get('MV2_AGENT_DIR')
  if (!agentFolder) return below
  const input = e.tool_input !== null && typeof e.tool_input === 'object' ? e.tool_input as Record<string, unknown> : {}
  const kind = e.tool_name === 'AskUserQuestion' ? 'question' : e.tool_name === 'ExitPlanMode' ? 'plan' : 'permission'
  const { choices, decisions, saves, modes } = kind === 'question'
    ? { choices: [], decisions: new Map(), saves: new Set<string>(), modes: {} } : permission(e.permission_suggestions, kind === 'plan')
  const asked = kind === 'question' ? questions(input) : []
  let reason: string | undefined
  if (e.agent_id !== undefined) reason = "A subagent's prompt: answer it in the terminal"
  else if (link.toolUseId === undefined) reason = "mv2 can't tell which call this prompt is for: answer it in the terminal"
  else if (asked.length === 0 && kind === 'question') reason = 'A question prompt with no questions mv2 can read: answer it in the terminal'
  else if (new Set(asked.map((q) => q.id)).size !== asked.length) reason = 'Two of its questions have the same text: answer it in the terminal'
  const id = newId()
  const launch = (await $.env.get('MV2_LAUNCH_ID')) || undefined
  const prompt: Open = { id, folder: `${agentFolder}/${FOLDER}`, answer: `${agentFolder}/prompts/${id}.answer.json`, launch,
    session: e.session_id, toolUseId: link.toolUseId, key: link.key, kind, tool: e.tool_name, input, decisions, saves, questions: asked, choices,
    modes, modeBefore: e.permission_mode }
  if (e.transcript_path) {
    try { prompt.transcript = { path: e.transcript_path, offset: (await $.fs.stat(e.transcript_path)).size } } catch { /* read from the start */ }
  }
  // A subagent's rows go to its own transcript, beside the conversation's (<session>/subagents/agent-<id>.jsonl);
  // its hook names the conversation's. The adapter finds that file itself; this says where its new rows start.
  if (e.agent_id !== undefined && e.transcript_path && e.session_id) {
    prompt.subagent = e.agent_id
    const own = `${e.transcript_path.slice(0, e.transcript_path.lastIndexOf('/'))}/${e.session_id}/subagents/agent-${e.agent_id}.jsonl`
    try { prompt.subagentOffset = (await $.fs.stat(own)).size } catch { prompt.subagentOffset = 0 }
  }
  try { version ??= (await $.session.version()).version } catch { /* unknown: mv2 treats it as unchecked */ }
  open.set(prompt.id, prompt)
  try {
    await $.fs.write(`${prompt.folder}/${prompt.id}.json`, JSON.stringify({
      schema: SCHEMA, id: prompt.id, instance, launch: launch ?? null, session: e.session_id ?? null,
      claude: version ?? null, tool_use_id: link.toolUseId ?? null, kind, tool: e.tool_name, asked_at: await now($),
      summary: kind === 'question' ? line(asked[0]?.question) || 'A question' : kind === 'plan' ? 'Approve the plan' : summary(e.tool_name, input),
      detail: { ...bounded(input), cwd: e.cwd ?? null, reason: link.reason ?? null, permission_mode: e.permission_mode ?? null },
      choices, questions: asked, answerable: reason === undefined, reason: reason ?? null, subagent: e.agent_id ?? null,
      transcript: prompt.transcript ?? null,
    }))
  } catch {
    open.delete(prompt.id)
    return below
  }
  opened(prompt)
  published()
  // Listed but never held: a subagent's ask may have no dialog, and holding it would block the subagent.
  if (reason !== undefined) return below
  const decided = await wait($, prompt, signal)
  return decided === undefined ? below : { ...below, decision: decided } as R
}

// MCP forms: Claude asks plugins before it draws the form, so the form is listed, never held.
export async function form($: EngineInterface, key: string, e: { mcp_server_name: string; message?: string; mode?: string;
  requested_schema?: unknown; session_id?: string }) {
  const agentFolder = await $.env.get('MV2_AGENT_DIR')
  if (!agentFolder) return
  const id = newId()
  const prompt: Open = { id, folder: `${agentFolder}/${FOLDER}`, answer: `${agentFolder}/prompts/${id}.answer.json`, key,
    launch: (await $.env.get('MV2_LAUNCH_ID')) || undefined, session: e.session_id, kind: 'form', input: {}, decisions: new Map(), saves: new Set(), questions: [], choices: [],
    modes: {} }
  open.set(prompt.id, prompt)
  try {
    await $.fs.write(`${prompt.folder}/${prompt.id}.json`, JSON.stringify({
      schema: SCHEMA, id: prompt.id, instance, launch: (await $.env.get('MV2_LAUNCH_ID')) || null, session: e.session_id ?? null,
      claude: version ?? null, tool_use_id: null, kind: 'form', tool: null, asked_at: await now($),
      summary: `${e.mcp_server_name}: ${line(e.message)}`.replace(/: $/, ''),
      detail: { server: e.mcp_server_name, message: typeof e.message === 'string' ? e.message.slice(0, 4096) : null, mode: e.mode ?? null,
        schema: preview(e.requested_schema) },
      choices: [], questions: [], answerable: false,
      reason: "An MCP server's form: answer it in the terminal (Claude asks plugins before it draws the form)",
      subagent: null, transcript: null,
    }))
  } catch {
    open.delete(prompt.id)
    return
  }
  opened(prompt)
}

// A session start (or a reload) owns no prompt yet: what an earlier load of the mod published is closed.
export async function sweep($: EngineInterface) {
  const agentFolder = await $.env.get('MV2_AGENT_DIR')
  if (!agentFolder) return
  const folder = `${agentFolder}/${FOLDER}`
  let names: string[]
  try { names = (await $.fs.list(folder)).map((entry) => entry.name) } catch { return }
  const launch = (await $.env.get('MV2_LAUNCH_ID')) || undefined
  for (const name of names) {
    const id = /^([0-9a-f-]{36})\.json$/.exec(name)?.[1]
    if (id === undefined || [...open.values()].some((p) => p.id === id)) continue
    if (!names.includes(`${id}.end.json`)) {
      let old: Record<string, unknown> = {}
      try { old = JSON.parse(await $.fs.read(`${folder}/${name}`)) } catch { /* its call stays unknown */ }
      try {
        await $.fs.write(`${folder}/${id}.end.json`, JSON.stringify({ schema: SCHEMA, id, kind: old.kind ?? null,
          launch: old.launch ?? null, session: old.session ?? null, tool_use_id: old.tool_use_id ?? null, transcript: old.transcript ?? null, how: 'closed', cause: 'stopped', at: await now($) }))
      } catch { continue }
      // A reload's: this launch's earlier load opened it. An earlier launch's prompts core closed at that launch's end.
      if (launch !== undefined && old.launch === launch && typeof old.session === 'string' && typeof old.kind === 'string') {
        transition(old.session, { type: 'closed', id, kind: old.kind, ...closedOutcome({ how: 'closed', cause: 'stopped' }) })
      }
    }
    await remove($, [`${folder}/${id}.json`])
  }
  endsSincePrune = 0
  await prune($, folder, END_RECORD)
}
