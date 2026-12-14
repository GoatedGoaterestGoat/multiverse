import type { EngineInterface, Register } from 'claude-code'
import { agePhrase, withAge } from './age'
import { DESCRIPTION, HINT, NAME, registerMultiverse } from './multiverse'
import { INBOX_LIMIT, currentLine, defaultConfig, isSubverse, parseConfig, parseItems, render, setBase } from './statusline'
import type { Config, Facts, PluginItem } from './statusline'
import { pythonEnv } from './python'
import { PRUNE_EVERY, prune, remove } from './prune'
import { retryMissing } from './records'
import { registerUsage } from './usage'
import { type Transition, closeAll, closeKeys, form, hold as holdPrompt, sweep, transitions, observedMode, subagentKeys, closeSubagent } from './prompts'
import { type DiskRecord, type Ending as StoredEnding, type Report, type Ticket, admit as storedAdmit,
  batch as storedBatch, bound as storedBound, fill as storedFill, fresh as storedFresh, latest as storedLatest, opening as storedOpening,
  loaded as storedLoaded, loadedIn as storedLoadedIn, newest as storedNewest, newestNoted as storedNewestNoted, noted as storedNoted,
  onNoted as storedOnNoted, pendingFor as storedPendingFor, queue as storedQueue, recover as storedRecover, reports as storedReports,
  drop as storedDrop, switchedFrom as storedSwitchedFrom, storing as storedStoring, take as storedTake, takesInput as storedTakesInput } from './stored'
import { publishQueue, reloaded } from './queue'
import type { QueueView } from './queue'
import { dialogIn, watch } from './dialog'

// Multiverse sends each message over this session's peer inbox at `next`
// priority, its text between `<<MV2 steer id=UUID>>` (or `follow-up`) and
// `<</MV2>>`. The model reads the text alone, without the tags or Claude's peer
// wrapper. On Claude Code 2.1.333 and newer, session.receive takes each message and
// submits its clean text as the person's own words:
// - A steer with `wait: false`: it enters the running turn after the tool calls
//   under way, stored as Claude's queued command, or starts a turn when idle.
// - A follow-up as a turn of its own once the current turn has ended.
// An older Claude takes no `wait: false` and queues a plugin's prompt at `later`, so
// there a steer to a busy agent is queued at `next` as its clean text: it merges at
// the next tool result, and session.append stores it without Claude's peer wrapper.
// One no tool result took would start a wrapped turn of its own, so prompt.submit
// drops it and submits it. An idle steer and every follow-up are submitted there too.
// - After an interruption Claude refuses a plugin's prompt until the person types,
//   so a message then joins Claude's queue as a peer prompt, and session.append
//   stores it without Claude's peer wrapper. Claude stores queued text as given, so
//   a tag left in it would show for good; the mod tells its stored row by that
//   text instead.
// When a message's row enters the conversation, the mod writes a receipt in the
// agent's directory for `mv2 deliver --check`.
// A question tagged `ask` never enters the conversation: the mod answers it
// with $.model.fork over the session's own transcript and writes the answer in
// the agent's directory for `mv2 ask`.
//
// It also reports this session's status to Multiverse: working while a
// main-loop turn runs, waiting while a permission prompt, a question or an MCP
// elicitation waits on the person, idle otherwise.

// `<<MV2>>` alone is the first version's tag, still found in older history.
// `id=` names one delivery attempt (core gives a retry an ID of its own), so a receipt is about that attempt.
// `sent=` is when the sender sent it (core's record time); older tags have none.
const TAG = /<<MV2(?: (steer|follow-up|ask|command|commands))?(?: id=([0-9a-fA-F-]{36}))?(?: sent=([0-9][0-9T:.+\-Z]*))?>>([\s\S]*)<<\/MV2>>/

type Message = { text: string; mode: "steer" | "follow-up" | "ask" | "command" | "commands"; id?: string; sent?: string }

// The tagged message in a text; undefined when the text carries none.
function tagged(text: string): Message | undefined {
  const match = TAG.exec(text)
  if (match === null) return undefined
  const mode = match[1] === "follow-up" || match[1] === "ask" || match[1] === "command" || match[1] === "commands" ? match[1] : "steer"
  return { text: match[4] ?? "", mode, id: match[2], sent: match[3] }
}

// An older mod's tag around a whole message, as Claude stored it: nothing before the tag but Claude's own peer header
// (inside its system reminder, or no wrapper at all for a prompt row), nothing after it but Claude's trailer. A tag
// anywhere else is quoted in the message's own text: an mv2 message starts with its "Message from" line, so a tag it
// quotes always has text before it. The one without that line, mv2's note when a focus ends, is a fixed sentence
// that quotes no tag.
const HEAD = /^\s*(?:<system-reminder>\s*)?(?:Another Claude session sent a message[^\n]*:\s*)?$/
const TAIL = /^\s*(?:This came from another Claude session[\s\S]*|<\/system-reminder>\s*)?$/

function enveloped(text: string): Message | undefined {
  const match = TAG.exec(text)
  if (match === null) return undefined
  if (!HEAD.test(text.slice(0, match.index)) || !TAIL.test(text.slice(match.index + match[0].length))) return undefined
  return tagged(match[0])
}

// Main-loop turn state. A subagent's or teammate's turn.start and turn.complete
// carry its agentId (turn.start since Claude Code 2.1.299's types say so); only
// the main loop's turns count, or a background subagent would leave "working".
let turnRunning = false

// Whether this module has seen a main-loop turn boundary since it loaded. A reload can come mid-turn, and Claude
// doesn't say whether a turn is running, so until a turn.start or turn.complete the state is unknown, not idle:
// a steer then takes the queued way (right either way), and no message is timed out before an observed idle moment.
let turnKnown = false
const idle = () => turnKnown && !turnRunning

// After an interruption Claude refuses a plugin's prompt ("the session was stopped and nobody has sent input
// since") until the person sends input, but not a peer prompt. Until the person types, a message stays in
// Claude's queue and runs as the peer prompt, its wrapper stripped where it is stored. A reload forgets this;
// Claude's next refusal sets it again. Not every interruption ends a turn: Esc on /compact only stops the compaction,
// and Esc on a `!` command only stores Claude's note of it.
let interrupted = false
const INTERRUPTED_NOTE = "[Request interrupted by user"

// Whether the person stopped the call a hook is in. Claude aborts its signal for that, and when the hook ran out of its
// own time, which its budget tells. An error's text can't say: a timeout or a lost connection is "aborted" too.
function stopped(next: { readonly signal?: { readonly aborted: boolean }; readonly budget?: { readonly ms: number; readonly remainingMs: number } }): boolean {
  const budget = next.budget
  return next.signal?.aborted === true && !(budget !== undefined && budget.ms > 0 && budget.remainingMs <= 0)
}

// The native session this process is on. A /clear moves the same process to a new one, which mv2 is told so
// it rebinds the agent: messages, usage and resume then follow the new session.
let sessionId: string | undefined

// What waits on the person, by key (`question:<id>`, `permission:<id>`,
// `elicitation:<id>`, `dialog:<n>`), with the tool or command it waits for. Any
// entry makes the session `waiting`.
const waiting = new Map<string, string>()

// Commands run so far: each one's dialog, while open, is `dialog:<n>` (hooks/dialog.ts).
let dialogs = 0

// Tool calls the permission check answered `ask`, by tool_use_id, with the
// check's reason and the call's input, until a prompt opens for one of them
// (the mode may settle the ask instead). A prompt carries no call ID, but it
// carries exactly the call's input (checked on every prompt recorded on
// 2.1.319), so it is paired by tool and input, never by order.
const asked = new Map<string, { tool: string; reason?: string; input: string }>()

// The input as text with its keys in order: two calls are the same call's only when this is equal.
function canonical(value: unknown): string {
  return JSON.stringify(value, (key, v) => v !== null && typeof v === "object" && !Array.isArray(v)
    ? Object.fromEntries(Object.entries(v as Record<string, unknown>).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))) : v) ?? ""
}

// Tools whose call is itself a question to the person.
const QUESTIONS = new Set(["AskUserQuestion", "ExitPlanMode"])
const FORM_ACTIONS = new Set(["accept", "decline", "cancel"])

// The status line under the prompt (statusline.ts holds the logic and the slot).
// A timer looks at its files' size and time,
// with no subprocess, and reads only what changed; `mv2 inbox --peek` runs only
// when one of the files that decide the unread count changed: the inbox, its
// cursor, the delivery ledger or the read marks. Plugin items add runtime.json (which declares them) and
// the file of each item that is on.
const REFRESH_MS = 2000
const watched = new Map<string, string>()
let statusConfig: Config = defaultConfig()
const statusFacts: Facts = { inbox: 0 }
let configText: string | undefined
let declared: PluginItem[] = []
const itemTexts: Record<string, string> = {}
let statusTimer: { cancel: () => void } | undefined
let statusRunning = false
let shown: string | undefined

// True when the file differs from the last time it was looked at (or is new).
async function changed($: EngineInterface, path: string, replaced = true): Promise<boolean> {
  let key = "missing"
  try {
    const stat = await (replaced ? retryMissing($, () => $.fs.stat(path)) : $.fs.stat(path))
    key = `${stat.mtimeMs}:${stat.size}`
  } catch { /* no such file */ }
  if (watched.get(path) === key) return false
  watched.set(path, key)
  return true
}

async function readFile($: EngineInterface, path: string): Promise<string | undefined> {
  try {
    return await retryMissing($, () => $.fs.read(path))
  } catch {
    return undefined
  }
}

function field(data: unknown, key: string): string | undefined {
  const value = typeof data === "object" && data !== null ? (data as Record<string, unknown>)[key] : undefined
  return typeof value === "string" ? value : undefined
}

async function refreshStatus($: EngineInterface) {
  if (statusRunning) return
  statusRunning = true
  try {
    const [directory, universe, cli] = await Promise.all(
      [$.env.get("MV2_AGENT_DIR"), $.env.get("MV2_UNIVERSE"), $.env.get("MV2_CLI")])
    if (!directory || !universe) return
    const configFile = `${universe}/statusline.json`
    const properties = `${directory}/properties.json`
    const [configChanged, propertiesChanged, inboxChanged, cursorChanged, ledgerChanged, marksChanged, runtimeChanged] =
      await Promise.all([
        changed($, configFile), changed($, properties), changed($, `${directory}/inbox.jsonl`, false), changed($, `${directory}/inbox.cursor`),
        changed($, `${directory}/inbox-state.json`), changed($, `${directory}/inbox-read.json`), changed($, `${directory}/runtime.json`)])
    let itemsChanged = false
    if (runtimeChanged) {
      // Status reports rewrite runtime.json often; the items it declares rarely change.
      let items: PluginItem[] | undefined
      try {
        items = parseItems(JSON.parse((await readFile($, `${directory}/runtime.json`)) ?? ""))
      } catch { /* mid-write: the next change reads it */ }
      if (items !== undefined && JSON.stringify(items) !== JSON.stringify(declared)) {
        declared = items
        itemsChanged = true
      }
    }
    if (configChanged) configText = await readFile($, configFile)
    if (configChanged || itemsChanged) {
      const { config, problem } = parseConfig(configText, declared)
      statusConfig = config
      if (problem && configChanged) $.ui.log(`multiverse: ${problem}; using the defaults`)
    }
    // Each plugin item that is on: its file, read when it changed. One that is off is not looked at.
    for (const item of declared) {
      const path = `${directory}/status-items/${item.name}.txt`
      if (!statusConfig.on[item.name]) {
        delete itemTexts[item.name]
        watched.delete(path)
      } else if (await changed($, path)) {
        itemTexts[item.name] = (await readFile($, path)) ?? ""
      }
    }
    for (const name of Object.keys(itemTexts)) if (!declared.some((item) => item.name === name)) delete itemTexts[name]
    statusFacts.plugins = itemTexts
    if (propertiesChanged) {
      try {
        const data: unknown = JSON.parse((await readFile($, properties)) ?? "")
        statusFacts.agent = field(data, "name")
        statusFacts.phase = field(data, "phase")
        statusFacts.summary = field(data, "summary")
      } catch { /* mid-write: the next change reads it */ }
    }
    if (statusFacts.universe === undefined) {
      if (!isSubverse(universe)) {
        statusFacts.universe = ""  // a root universe is left out of the agent item
      } else {
        try {
          statusFacts.universe = field(JSON.parse((await readFile($, `${universe}/universe.json`)) ?? ""), "name") ?? ""
        } catch { /* the name shows once universe.json reads */ }
      }
    }
    if ((inboxChanged || cursorChanged || ledgerChanged || marksChanged) && cli) {
      try {
        const result = await $.process.run([cli, "inbox", "--peek", "--json"], { timeoutMs: 10000 })
        const data: unknown = result.exitCode === 0 ? JSON.parse(result.stdout) : undefined
        const messages = typeof data === "object" && data !== null ? (data as { messages?: unknown }).messages : undefined
        if (Array.isArray(messages)) statusFacts.inbox = Math.min(messages.length, INBOX_LIMIT)
      } catch { /* keep the last count */ }
    }
    setBase(render(statusConfig, statusFacts))
    const line = currentLine()
    if (line !== shown) {
      shown = line
      $.ui.status(line)
    }
  } finally {
    statusRunning = false
  }
}

let prompts = 0
let reported: string | undefined
let registered = false
let reporting = false

// The status as it stands once the first `sent` reports have gone: a call's ending not yet sent keeps it working, so
// a report can carry that ending together with the idle it allows.
function status(sent: Report[] = []): string {
  return waiting.size > 0 ? "waiting" : turnRunning || storedReports.some((r) => r.holds && !sent.includes(r)) ? "working" : "idle"
}

// A report of stored rows goes once they are in the transcript file: Claude raises turn.complete about 0.1-0.2 s
// before it writes a turn's last rows, and core reads the rows the report covers. Until then the agent stays working
// (an ending's place holds it), so a call's end goes with or before the idle report; once TURN_ROWS_WAIT_MS have
// passed by the clock (each read and each pause is cut to what is left, since a read is a process that can take long,
// and a lookup that never answers is cut off one pause later), it names the newest row it noted, which core looks
// for in the file within its own bound.
const TURN_ROWS_WAIT_MS = 2000
const TURN_ROWS_POLL_MS = 50
const TURN_ROWS_READ_MS = 2000

// A lookup that was under way when a /clear set the new conversation's id must not put the old one back.
let starts = 0  // main-conversation turn starts, continuations included
let clears = 0

async function sessionNow($: EngineInterface) {
  if (sessionId === undefined) {
    const before = clears
    try {
      const id = await $.session.id()
      if (sessionId === undefined && clears === before) {
        sessionId = id
        storedLoadedIn(id)
      }
    } catch { /* not yet known */ }
  }
  return sessionId
}

const TAIL_BYTES = 262144

async function rowsOnDisk($: EngineInterface, path: string, timeoutMs: number): Promise<DiskRecord[]> {
  // The top-level row ids of the complete records in the file's last 256 KiB, in order: a turn's last rows are at its
  // end. A last line without its newline is still being written, and the first may be cut by the tail: neither
  // proves anything, nor does an id nested inside another row.
  try {
    const result = await $.process.run(["sh", "-c", `tail -c ${TAIL_BYTES} "$1"`, "rows", path], { timeoutMs })
    if (result.exitCode !== 0 || result.isStdoutTruncated) return []
    const lines = result.stdout.split("\n")
    lines.pop()  // what follows the last newline: a torn record, or nothing
    if (result.stdout.length >= TAIL_BYTES) lines.shift()
    const records: DiskRecord[] = []
    for (const line of lines) {
      try {
        const record = JSON.parse(line) as { uuid?: unknown } | null
        if (record !== null && typeof record === "object" && typeof record.uuid === "string") records.push({ uuid: record.uuid })
      } catch { /* not a whole record */ }
    }
    return records
  } catch {
    return []
  }
}

// A conversation's transcript, beside the current one: the same folder, named after its session, as Claude names
// each one (2.1.332 at startup, after /clear and after /resume). Never the current path as it stands: during a switch
// Claude names the new conversation's file before the mod's own session id moves. A path with no folder: none.
function transcriptOf(current: string | undefined, session: string | undefined) {
  if (current === undefined || session === undefined) return current
  const folder = current.lastIndexOf("/")
  return folder < 0 ? undefined : `${current.slice(0, folder + 1)}${session}.jsonl`
}

// A report is proved once its own conversation's file holds the rows it covers: every row admitted up to its boundary
// noted (an ending's boundary is drawn once Claude's own part of turn.complete has returned: rows Claude stores for
// the call come until then), and the newest of them in the file. Its own conversation's file: Claude keeps the old one
// after a /clear, so a report a /clear overtakes is still proved there. The reads keep to the bound; the backstop, one
// pause later, sends it even when a lookup never answers.
async function prove($: EngineInterface, place: Report) {
  let done = false
  let disk: DiskRecord[] = []
  let through: string | undefined
  const finish = () => {
    if (done) return
    done = true
    // Not proved in time. A report that only covers rows goes no further: the next one covers them, and nothing waits
    // on it. Named after a row the file doesn't hold yet (Claude writes a typed /compact's only once the compaction
    // has run), it would start the next report past rows Claude writes before that one. A call's start, its end or a
    // command's end must go: with the newest row it noted (a 'file' report's, the file's last it read), which core
    // looks for in the file within its own bound.
    const fileLast = disk[disk.length - 1]?.uuid
    const proved = through ?? (place.scope === "file" ? fileLast : undefined)
    if (proved === undefined && !place.starting && !place.ending && !place.commandEnding) storedDrop(place)
    else storedFill(place, proved ?? storedNewestNoted(place) ?? fileLast)
    void report($)
  }
  $.clock.after(TURN_ROWS_WAIT_MS + TURN_ROWS_POLL_MS, finish)
  try {
    const deadline = (await $.clock.now()) + TURN_ROWS_WAIT_MS
    const path = transcriptOf((await $.session.info()).transcriptPath, place.session)
    while (!done) {
      const left = deadline - await $.clock.now()
      if (left <= 0) break
      if (!storedStoring(place)) {
        if (!path) break  // no file to read: it goes with the newest row noted
        disk = await rowsOnDisk($, path, Math.min(TURN_ROWS_READ_MS, left))
        if (done) break
        const found = storedLatest(place, disk)
        if (found.complete) {
          through = found.through
          break
        }
      }
      const after = deadline - await $.clock.now()
      if (after <= 0) break
      // A row noted, an ending's boundary drawn or the next read: whichever comes first. The pause a wake-up beats is
      // left running: it must not reject unheard when the plugin unloads meanwhile.
      const pause = $.clock.sleep(Math.min(TURN_ROWS_POLL_MS, after))
      pause.catch(() => {})
      await Promise.race([pause, new Promise<void>((resolve) => { storedOnNoted(resolve) })])
    }
  } catch { /* no file to prove a row by: it goes with the newest row noted */ }
  finish()
}

// Rows Claude stores together go in one report: a local command's caveat, name and output, between calls or during
// one, and a slash run's (whose run rides on its name row, which core credits only with its caveat in the same
// report). Rows stored between calls are reported once they stop arriving for QUIET_ROWS_MS, under their own
// conversation; during a call, an outside input (a steer, a typed prompt or command, a slash run's rows) starts the
// same wait, and the call's other rows don't extend it. A call starting or ending meanwhile takes them into its own
// report, and a switch away from their conversation sends them at once.
const QUIET_ROWS_MS = 150
const quietTimers = new Map<string, { cancel: () => void }>()

function quietRows($: EngineInterface, session: string) {
  quietTimers.get(session)?.cancel()
  quietTimers.set(session, $.clock.after(QUIET_ROWS_MS, () => { quietFlush($, session) }))
}

// `now`: a switch away from the conversation, whose rows go before its move, an open end's range drawn with them.
function quietFlush($: EngineInterface, session: string, now = false) {
  quietTimers.get(session)?.cancel()
  quietTimers.delete(session)
  if (!storedFresh(session)) return  // a report queued since covers them
  // A call's end still open covers these rows once its proof draws it; a report queued now would draw it early, before
  // the call's turn_duration row. Look again after it.
  if (!now && storedOpening(session)) {
    quietRows($, session)
    return
  }
  const place = storedQueue(session)
  if (place !== undefined) void prove($, place)
}

// An outside input stored while a call runs (a steer or a typed prompt, queued at a tool result) is reported once
// the rows stored with it are in, so its join goes in its place among the call's events.
const OUTSIDE = new Set(["composer", "peer", "peer-send-message", "plugin"])

const ENDINGS: Record<string, StoredEnding> = { answer: "finished", refusal: "finished", aborted: "interrupted", error: "error" }

function endingOf(reason: string | undefined, aborted: boolean | undefined): StoredEnding {
  return ENDINGS[reason ?? ""] ?? (aborted ? "interrupted" : "finished")
}

// Report the current status once it changes, one report at a time, so a
// burst of changes ends with the latest state. The first report also tells
// Multiverse this launch's mod is loaded. A report also carries the prompts'
// opens and ends seen since the last one (prompts.ts), which core records
// before the report's status: an end goes with or before the change that ends
// its wait. One call carries one conversation's, at most TRANSITIONS of them;
// a batch that fails TRANSITION_TRIES times is dropped, so it can never keep
// the status from being reported (core closes what it still holds open from
// its own reads and the launch's end).
const TRANSITIONS = 32
const TRANSITION_TRIES = 3
let transitionFailures = 0

function uuidOf(result: object): string | undefined {
  return "uuid" in result && typeof result.uuid === "string" ? result.uuid : undefined
}

async function report($: EngineInterface) {
  if (recovering !== undefined) await recovering
  if (statusHeld && storedBatch(1, moving).length === 0) return
  if (reporting) return
  reporting = true
  try {
    // Not an mv2 command: agents report their phase, never their status. A report started as a session ends (after a
    // hold, a form or a sweep) finds no engine: there is nothing left to report.
    let python
    try { python = await $.env.get("MV2_PYTHON") } catch { return }
    if (!python) return
    // While a conversation switch's move isn't recorded, the new conversation's edges wait: core drops a batch for a
    // conversation other than the one it has recorded. Another conversation's still go (an old one's must, before
    // the move), as the turn edges do.
    while (!registered || reported !== status() || promptBatch().length > 0 || storedBatch(1, moving).length > 0) {
      const argv = [python, "-m", "multiverse.tools.runtime_update", "--status", ""]
      const batch = promptBatch()
      const session = batch[0]?.session
      if (session !== undefined) {
        argv.push("--prompt-events-json", JSON.stringify(batch.map((t) => t.event)), "--prompt-session-id", session)
      }
      const edges = storedBatch(TRANSITIONS, moving)
      const turnSession = edges[0]?.session
      if (turnSession !== undefined) {
        argv.push("--turn-events-json", JSON.stringify(edges.map((t) => t.event)), "--turn-session-id", turnSession)
      }
      // The status once these edges have gone: a prompt turn's end in this batch goes with the idle it allows.
      const value = status(edges)
      argv[4] = value
      // v2 reads a tag's send time, v3 also runs Claude's commands for mv2 and v4 publishes the prompts the agent
      // waits on; mv2 relies on each only for a mod that registered it.
      if (!registered) argv.push("--bridge", "claude-mod-v4")
      let result
      try {
        result = await $.process.run(argv, { timeoutMs: 10000, env: await pythonEnv($) })
      } catch (error) {
        // A timeout or a refusal (Claude runs a mod's calls only once its trust prompt is answered) is logged like
        // a failed exit; the next status change tries again.
        $.ui.log(`multiverse: status report failed: ${error instanceof Error ? error.message : String(error)}`)
        failed(batch, edges)
        return
      }
      if (result.exitCode !== 0) {
        $.ui.log(`multiverse: status report failed: ${result.stderr.trim()}`)
        failed(batch, edges)
        return
      }
      takeTransitions(batch)
      storedTake(edges)
      if (edges.length > 0) statusHeld = false
      transitionFailures = 0
      reported = value
      registered = true
    }
  } finally {
    reporting = false
  }
}

// The prompt transitions one report carries: the first conversation's in the queue whose move no switch waits for,
// in their order, at most TRANSITIONS of them.
function promptBatch(): Transition[] {
  const session = transitions.find((t) => !moving.has(t.session))?.session
  return session === undefined ? [] : transitions.filter((t) => t.session === session).slice(0, TRANSITIONS)
}

function takeTransitions(batch: Transition[]) {
  for (const sent of batch) {
    const at = transitions.indexOf(sent)
    if (at >= 0) transitions.splice(at, 1)
  }
}

function failed(batch: Transition[], edges: Report[]) {
  if (batch.length === 0 && edges.length === 0) return
  transitionFailures += 1
  if (transitionFailures < TRANSITION_TRIES) return
  takeTransitions(batch)
  storedTake(edges)
  transitionFailures = 0
}

// Tell mv2 this process moved to another session (a /clear, a /resume or a fork), once Claude's own process file names it. Core also
// reads that file, so reporting only after it has changed means no later read of it can still show the old session
// (its writes only move forward). Claude starts that write before the SessionStart hooks but does not wait for it.
// Once: core refuses what it cannot prove (an outdated launch, a session that is not this agent's); a refusal, or a
// file that never shows the new session, is logged and never retried.
const PROCESS_FILE_WAIT_MS = 5000
const PROCESS_FILE_POLL_MS = 100
// An end's bound and its backstop, then every try a batch gets before it is dropped (each report allowed 10 s).
const MOVE_EDGES_WAIT_MS = TURN_ROWS_WAIT_MS + TURN_ROWS_POLL_MS + TRANSITION_TRIES * 10000
// The conversations switches moved to whose moves aren't recorded (or given up) yet: their edges wait. The moves go
// one at a time, in order, each from the conversation core has recorded.
const moving = new Set<string>()
let moves: Promise<void> = Promise.resolve()
let recorded: string | undefined  // the conversation core has, once a switch has moved this load at all
let newest: string | undefined    // the conversation the latest switch moved to
// A switch's old conversation hands its turn edges and prompt events to core before Claude moves on: Claude waits for
// its SessionEnd hooks before it switches and before its process file names the new conversation, which any mv2 read
// then follows (core rebinds the agent itself, and drops the old conversation's edges sent after). Claude cuts the
// hooks off at about 1.5 s (2.1.332): past this bound the switch goes on, and the move's own order still holds.
const SWITCH_ENDS = new Set(["clear", "resume"])
const SWITCH_HANDOVER_MS = 1200

// The old conversation's last report covers its file up to its last row: a compaction's, and a local command's
// output, which Claude writes without telling the mod which turn it ends.
async function handedOver($: EngineInterface, conversation: string) {
  try {
    const place = storedQueue(conversation, { scope: "file" })
    if (place !== undefined) void prove($, place)
    const deadline = (await $.clock.now()) + SWITCH_HANDOVER_MS
    for (;;) {
      if (!storedPendingFor(conversation) && !transitions.some((t) => t.session === conversation)) return
      void report($)
      const left = deadline - await $.clock.now()
      if (left <= 0) return
      const pause = $.clock.sleep(Math.min(TURN_ROWS_POLL_MS, left))
      pause.catch(() => {})
      await pause
    }
  } catch { /* Claude's bound for the hook passed, or the plugin unloaded: the switch goes on */ }
}

// What moves this process to another conversation: a /clear (a new one), a /resume or a fork (another one). Claude
// raises classic.SessionStart for each, with the conversation's id; a typed /resume raises no session.start. A
// resumed launch's own start raises one with source resume too, which moves nothing.
const SWITCHES = new Set(["clear", "resume", "fork"])

async function processFileSession($: EngineInterface) {
  try {
    const result = await $.process.run(["sh", "-c", 'cat "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/sessions/$PPID.json"'],
      { timeoutMs: 2000 })
    const record = JSON.parse(result.stdout) as { sessionId?: unknown }
    return typeof record.sessionId === "string" ? record.sessionId : undefined
  } catch {
    return undefined
  }
}

async function moved($: EngineInterface, previous: string, session: string, reason: string) {
  // It runs on its own after a switch: a wait the plugin's unloading cuts short has no one to tell, and nothing left
  // to record. Its own failures are logged below. Once it is done, recorded or not, the new conversation's edges go.
  try {
    await recordMove($, previous, session, reason)
  } catch { /* the plugin unloaded while it waited */ } finally {
    moving.delete(session)
    try { void report($) } catch { /* the plugin unloaded */ }
  }
}

async function recordMove($: EngineInterface, cleared: string, session: string, reason: string) {
  const python = await $.env.get("MV2_PYTHON")
  if (!python) return
  // Core takes a move only from the conversation it has, and only to the one Claude's process file names: after an
  // earlier move that couldn't be recorded, that is still the one before it.
  const previous = recorded ?? cleared
  let published = false
  for (let waited = 0; waited <= PROCESS_FILE_WAIT_MS; waited += PROCESS_FILE_POLL_MS) {
    if (newest !== session) break  // a later /clear moved on before Claude named this one: core would refuse it
    if (await processFileSession($) === session) { published = true; break }
    await $.clock.sleep(PROCESS_FILE_POLL_MS)
  }
  if (!published) {
    if (newest === session) $.ui.log("multiverse: the move to a new session was not recorded: Claude's process file never named it")
    return
  }
  // The old conversation's turn and prompt edges reach core first: core drops a batch for a conversation it no
  // longer has recorded, so a move recorded before them would lose the starts and ends of its turns. An edge leaves
  // the queue only once core has taken it; past the bound, the move goes anyway.
  const deadline = (await $.clock.now()) + MOVE_EDGES_WAIT_MS
  const left_ = (conversation: string) => storedPendingFor(conversation) || transitions.some((t) => t.session === conversation)
  while (left_(previous) || left_(cleared)) {
    void report($)
    const left = deadline - await $.clock.now()
    if (left <= 0) break
    await $.clock.sleep(Math.min(TURN_ROWS_POLL_MS, left))
  }
  try {
    const result = await $.process.run([python, "-m", "multiverse.tools.runtime_update", "--native-session-id", session,
      "--previous-session-id", previous, "--session-reason", reason], { timeoutMs: 10000, env: await pythonEnv($) })
    if (result.exitCode !== 0) $.ui.log(`multiverse: the move to a new session was not recorded: ${result.stderr.trim()}`)
    else recorded = session
  } catch (error) {
    $.ui.log(`multiverse: the move to a new session was not recorded: ${String(error)}`)
  }
}

// A call has finished or run: nothing of it waits on the person any more. A
// prompt that matched no call ends with the next finished call of its tool.
// `cause` says how its published prompt ended, if one is still open: "resolved" (the call ended without mv2's
// answer), "person" (it ran, so someone allowed it) or "denied".
function settle($: EngineInterface, id: string | undefined, tool?: string, cause = "resolved") {
  if (id === undefined) return
  asked.delete(id)
  const keys = [`question:${id}`, `permission:${id}`]
  const unmatched = [...waiting].find(([key, name]) => key.startsWith("permission:unmatched-") && name === tool)
  if (unmatched !== undefined) keys.push(unmatched[0])
  closeKeys($, keys, cause)
  const removed = keys.map((key) => waiting.delete(key))
  if (removed.some(Boolean)) void report($)
}

// A message Claude has but hasn't stored yet: its ID (one delivery attempt), for its not-delivered receipt. A
// refused one stays waiting, so a row that turns up after all still marks it delivered. `refused` is "unsure" after
// a timeout and "definite" after Claude's own refusal.
// Every message goes to Claude as its clean text, which is how its stored row is told: `route` says how it went,
// queued (a steer left in Claude's queue, stored as a peer row) or submitted (as the person's own words, stored as
// the plugin's prompt row), and only rows of that kind are matched against it.
type Route = "queued" | "submitted"
type Waiting = { id?: string; text?: string; sent?: string; mode?: Message["mode"]; route?: Route;
  refused?: "unsure" | "definite"; written?: Promise<void>; taken?: number; settled?: boolean }

// How long an idle session may leave a taken message unstored before it counts as not delivered. Idle means an
// observed one (idle()): a session just loaded, or still starting, has shown no turn boundary yet.
const STORE_GRACE_MS = 5000

// Messages Claude has but hasn't stored yet, oldest first.
const waitingRows: Waiting[] = []

function hold($: EngineInterface, message: Message, route: Route): Waiting {
  const entry: Waiting = { id: message.id, text: message.text, sent: message.sent, mode: message.mode, route }
  waitingRows.push(entry)
  queueChanged($)
  return entry
}

// Whether the queue file lists every mv2 message Claude holds: from a launch's first load, or once the session has
// been idle since a reload (queue.ts).
let queueComplete = false
// How long the session must stay idle after a turn for its queue to count as empty: Claude starts what it queued as
// soon as a turn ends.
const QUEUE_SETTLE_MS = 1500

// mv2's messages Claude holds now, oldest first: taken and neither stored nor refused. One refused for good isn't
// held. One not stored in time (unsure) isn't listed either, since it may never come, but until the session has
// settled idle after a turn end Claude may still hold it, so coverage is unknown meanwhile.
function queueView(now: number): QueueView {
  const entries = waitingRows.filter((entry) => entry.id !== undefined && !entry.refused)
  for (const entry of entries) entry.taken ??= now
  const unsure = waitingRows.some((entry) => entry.id !== undefined && entry.refused === "unsure" && !entry.settled)
  return { complete: queueComplete && !unsure, why: queueComplete ? "unsure" : "reloaded",
           entries: entries.map((entry) => ({ id: entry.id ?? "", mode: entry.mode ?? "steer", since: entry.taken ?? now })) }
}

function queueChanged($: EngineInterface) {
  void publishQueue($, queueView, () => sessionId)
}

// Whose a stored row (or the peer prompt Claude runs) is: a message the mod sent this way as clean text, or one an
// older mod sent inside its tag. When both fit, containment decides: a tag inside the waiting text is that message's
// own words (a message about this protocol), so the waiting message wins; a tag around the waiting text is the outer
// envelope of an older message, which names its message exactly, so the tag wins. `enveloped` says the tag won, so
// its envelope is the row's to strip.
function rowMessage(text: string, route: Route): { message: Message; enveloped: boolean } | undefined {
  const waiting = waitingIn(text, route)
  const older = enveloped(text)  // only a tag around the whole message; a quoted one never names a message
  if (waiting !== undefined && (older === undefined || waiting.text.includes(TAG.exec(text)?.[0] ?? "")))
    return { message: waiting, enveloped: false }
  return older === undefined ? undefined : { message: older, enveloped: true }
}

// The message, sent by `route`, that a stored row (or the peer prompt Claude runs) holds: of those still waiting whose
// whole text it contains, the longest (so a short text inside a longer one doesn't take its row), the oldest among
// equals, which is Claude's own order. Claude refusing one for good means it's never stored.
function waitingIn(text: string, route: Route): Message | undefined {
  let found: Waiting | undefined
  for (const entry of waitingRows) {
    if (entry.route !== route || entry.text === undefined || entry.refused === "definite" || !text.includes(entry.text)) continue
    if (found === undefined || entry.text.length > (found.text ?? "").length) found = entry
  }
  return found === undefined || found.text === undefined ? undefined
    : { text: found.text, mode: found.mode ?? "steer", id: found.id, sent: found.sent }
}

// The opening an older mod wrote around a prompt it submitted, and only that, at the very start of a text. Claude
// shows a submitted prompt's text in its queue line until it runs, so the mod now submits it clean.
const OPENING = /^<<MV2 id=[0-9a-fA-F-]{36}(?: sent=[0-9][0-9T:.+\-Z]*)?>>/

function forget($: EngineInterface, entry: Waiting) {
  const index = waitingRows.indexOf(entry)
  if (index >= 0) waitingRows.splice(index, 1)
  queueChanged($)
}

function pending(): Waiting[] {
  return waitingRows.filter((entry) => !entry.refused)
}

// The waiting message a stored row's tag names; a row carries none, or names nothing waiting, after a reload.
function waitingFor(id: string | undefined): Waiting | undefined {
  return id === undefined ? undefined : waitingRows.find((entry) => entry.id === id)
}

// Not delivered, as far as the mod can tell: Claude refused it or never stored it. A receipt names one attempt.
// It has a file of its own beside the delivery receipt, and a delivery wins wherever both exist, so a refusal
// whose write finishes after the row was stored, even across a reload, never hides the delivery.
// Definite, and so retryable, are Claude's own refusal and the mod's before it queued anything (a message kept out
// of Claude's queue so it can't overtake an earlier command; it never called next()). Once a message is queued it
// may yet run, so nothing later is definite. A row still missing after a timeout may yet come:
// Claude holds a taken message while a local command such as /compact, or a dialog, holds its turn, and stores
// it afterwards, so a retry then would run it twice. Core reports that one as not confirmed. Claude refusing the
// held submit afterwards is the proof, so its refusal replaces an unsure one; an unsure one never replaces it.
async function refuse($: EngineInterface, entry: Waiting, reason: string, definite = true) {
  if (entry.id === undefined || entry.refused === "definite" || (!definite && entry.refused)) return
  entry.refused = definite ? "definite" : "unsure"
  queueChanged($)
  const id = entry.id
  const write = async () => {
    const directory = await $.env.get("MV2_AGENT_DIR")
    if (!directory) return
    const at = await $.clock.now()
    await $.fs.write(`${directory}/claude-receipts/${id}.not-delivered.json`,
      JSON.stringify({ id, delivered: false, definite, reason, at }) + "\n")
  }
  // One write at a time per attempt, in the order decided here: writes finish in any order, and an unsure one
  // still running when Claude refuses would otherwise land last, leaving a refused message unconfirmed for good.
  const previous = entry.written ?? Promise.resolve()
  entry.written = previous.then(write, write)
  await entry.written
}

// A taken message must be stored within a few seconds of the session being idle.
function expireLater($: EngineInterface, entries: Waiting[]) {
  if (entries.length === 0) return
  $.clock.after(STORE_GRACE_MS, () => {
    if (!idle()) return  // the end of the turn running decides
    for (const entry of entries) {
      if (pending().includes(entry)) void refuse($, entry, `Claude didn't store it within ${STORE_GRACE_MS / 1000} seconds while idle`, false)
    }
  })
}

// Messages already taken when a main-loop turn started; one still unstored at its end was not delivered.
let takenBeforeTurn: Waiting[] = []

// The text the model reads: with its age when it reaches the model more than ten minutes after it was sent.
async function aged($: EngineInterface, text: string, sent: string | undefined): Promise<string> {
  return sent === undefined ? text : withAge(text, agePhrase(sent, await $.clock.now()))
}

// mv2's own entries into Claude's queue go in the order they reached the mod: a command is checked against Claude's
// list before it runs, so a prompt that arrives just after it must wait for that check, or a follow-up would overtake
// the command in Claude's first-in, first-out queue.
let lane: Promise<void> = Promise.resolve()
function inLane(step: () => Promise<void>) {
  // A step that fails must not stop the ones after it.
  lane = lane.then(step).catch(() => undefined)
}
// How long a message entering Claude's queue as a peer prompt waits for the entries before it in the lane (a command's
// check against Claude's list, which Claude answers at once): bounded, so the hook it waits in never runs out of time.
const ADMIT_WAIT_MS = 2000

// The first Claude Code whose $.prompt.submit takes `wait: false`. An older one forwards only text and asUser and queues
// a plugin's prompt at `later`, behind the whole turn, so a steer to a busy agent goes the old way, through Claude's queue
// at `next`. The old way goes once Claude's stable channel reaches 2.1.333.
const JOINS_SINCE = [2, 1, 333]
let joins: Promise<boolean> | undefined

// Whether a Claude Code version takes `wait: false`; one that doesn't read as a version doesn't.
export function takesWait(version: string): boolean {
  const found = /^(\d+)\.(\d+)\.(\d+)/.exec(version)
  if (found === null) return false
  const parts = found.slice(1).map(Number)
  const at = parts.findIndex((part, index) => part !== JOINS_SINCE[index])
  return at === -1 || (parts[at] ?? 0) > (JOINS_SINCE[at] ?? 0)
}

// Whether this session's Claude puts a submitted steer into the running turn. Read once a load; a version that can't be
// read counts as older, which works everywhere.
export function steersJoin($: EngineInterface): Promise<boolean> {
  // A Claude whose engine throws here, lacking the call, reads as older too, never failing the message's hook.
  joins ??= Promise.resolve().then(() => $.session.version()).then(({ version }) => takesWait(version), () => false)
  return joins
}

// What the mod submits for a message, as the person's own words: where steers join, a steer with `wait: false`, into
// the running turn (or a turn of its own when idle); a follow-up, and any message elsewhere, without.
export function submission(message: { text: string; mode: string }, join: boolean): { text: string; asUser: true; wait?: false } {
  return { text: message.text, asUser: true, ...(join && message.mode === "steer" ? { wait: false as const } : {}) }
}

function submit($: EngineInterface, message: Message, join: boolean) {
  const entry = hold($, message, "submitted")
  if (idle()) expireLater($, [entry])
  // A hook must not wait for its own submit, so leave the hook first.
  $.clock.after(0, () => inLane(async () => {
    $.prompt.submit(submission(message, join)).then((result) => {
      if (result === undefined || result === null || typeof result !== "object" || !("drop" in result)) return
      // Refused, so it never enters the conversation: forget it, and send later messages the peer way.
      forget($, entry)
      void refuse($, entry, String(result.drop))
      interrupted = true
      $.ui.log(`multiverse: message not submitted: ${String(result.drop)}`)
    }, (error) => $.ui.log(`multiverse: message not submitted: ${String(error)}`))
  }))
}

// A delivery's receipt, written once its row is stored: the attempt, its route and when, and the row with its launch
// and conversation, so a later load of the launch knows the row's delivery after a hot reload (recoverAttempts).
async function receipt($: EngineInterface, entry: { id?: string }, route: string, row?: string, session?: string) {
  const [directory, launch] = await Promise.all([$.env.get("MV2_AGENT_DIR"), $.env.get("MV2_LAUNCH_ID")])
  if (entry.id === undefined || !directory) return
  const at = await $.clock.now()
  const named = row !== undefined && session !== undefined && launch ? { row, launch, session } : {}
  await $.fs.write(`${directory}/claude-receipts/${entry.id}.json`, JSON.stringify({ id: entry.id, route, at, ...named }) + "\n")
}

// After a hot reload: the deliveries an earlier load of this launch stored rows for in the conversation, from the
// receipts it wrote in the last RECOVER_MS that name their row, launch and conversation. The earlier load may have
// unloaded before its report carried them (Claude stores a follow-up taken in behind a call, then reloads), and this
// load never sees those rows stored: its marked first report carries them (stored.ts recover), and core attributes the
// rows it derives for the window. A receipt naming no row (a mod from before this) is left alone: no text decides
// whose a row is. A row two receipts name is left out.
const RECOVER_MS = 60000
const RECOVER_MAX = 64
const RECEIPT_FILE = /^[0-9a-f-]{36}\.json$/

async function recoverAttempts($: EngineInterface) {
  const [directory, launch] = await Promise.all([$.env.get("MV2_AGENT_DIR"), $.env.get("MV2_LAUNCH_ID")])
  const session = await sessionNow($)
  if (!directory || !launch || session === undefined) return
  const folder = `${directory}/claude-receipts`
  const since = (await $.clock.now()) - RECOVER_MS
  let entries
  try { entries = await $.fs.list(folder) } catch { return }
  const recent = entries.filter((entry) => RECEIPT_FILE.test(entry.name) && entry.mtimeMs >= since)
    .sort((a, b) => b.mtimeMs - a.mtimeMs).slice(0, RECOVER_MAX)
  const attempts: Record<string, string> = {}
  const doubtful = new Set<string>()
  for (const entry of recent) {
    let record: Record<string, unknown>
    try { record = JSON.parse(await $.fs.read(`${folder}/${entry.name}`)) as Record<string, unknown> } catch { continue }
    const { id, row, at } = record ?? {}
    if (typeof id !== "string" || `${id}.json` !== entry.name || typeof row !== "string" || typeof at !== "number" ||
        at < since || record.launch !== launch || record.session !== session) continue
    if (row in attempts) doubtful.add(row)
    attempts[row] = id
  }
  for (const row of doubtful) delete attempts[row]
  if (Object.keys(attempts).length > 0) storedRecover(session, attempts)
}

// After a hot reload, the load's first status goes with or after its first stored report: core derives the rows no
// plugin noted (the earlier load's call end, the inputs it took in) before the status that came after them. Claude
// stores its notice of the reload right after the load starts, so that report comes within a few hundred ms; at most
// TURN_ROWS_WAIT_MS. The receipts are read first, so that report carries their deliveries; the reports wait for that
// read TURN_ROWS_WAIT_MS at most (its session id lookup can hang), and a later answer goes unused.
let statusHeld = false
let recovering: Promise<void> | undefined

// Answer a side question over the session's own transcript; nothing is added
// to the conversation.
async function answer($: EngineInterface, message: Message) {
  const directory = await $.env.get("MV2_AGENT_DIR")
  if (message.id === undefined || !directory) return
  const result = await $.model.fork({ prompt: message.text })
  const at = await $.clock.now()
  const record = result.isAnswered
    ? { id: message.id, answered: true, text: result.text, usage: result.usage, at }
    : { id: message.id, answered: false, reason: result.reason, usage: "usage" in result ? result.usage : undefined, at }
  await $.fs.write(`${directory}/claude-asks/${message.id}.json`, JSON.stringify(record) + "\n")
}

// Commands mv2 manages itself, refused here too (core refuses them first): a second guard, matched against the name
// exactly as Claude's own list gives it.
const MANAGED = new Set(["exit", "quit", "resume", "login", "logout", "restart", "multiverse"])
const OUTPUT_LIMIT = 64 * 1024

// A command that expands into a prompt (a skill, a plugin's or an MCP prompt) starts a main-loop turn whose text names
// it (`<command-name>/NAME</command-name>`), as the run resolves: just before it or, more often, just after. The
// command a run is waiting on, or has just finished with no output, and whether its turn started.
// Several runs can wait at once (queued behind a busy turn), so each has its own watch, oldest first.
// `before` is the conversation as the run was handed to Claude: a run that resolves without changing it stored no
// line of its own, so a same-name line already at the end belongs to an earlier run.
// `overtaken`: a later run of the same command was handed over while this one waited; it may run as soon as this
// one resolves, so the end of the conversation could be its line, and none is read back for this run.
// `started`: this run's own row reached session.append under the multiverse plugin's name (/compact's `/compact`
// prompt row, another command's `<command-name>` row), so the run is the one Claude runs. `contested`: a row of the
// same command came from anyone else (the person's own, which Claude files as the engine's, or another plugin's) while
// this run waited, so a line at the end may be theirs. A line is read back only for a started, uncontested run.
type Watch = { name: string; prompted: boolean; seen?: () => void; before?: string; overtaken?: boolean;
  started?: boolean; contested?: boolean; id?: string }  // id: mv2's run (its slash record), for the turn events
const watching: Watch[] = []
const PROMPT_WINDOW_MS = 2000
// What Claude shows for a command that prints only on screen (/compact's "Compacted (ctrl+o to see full summary)",
// /effort's "Set effort level to ..."): $.command.run answers those with no text (2.1.316), and the session stores
// the line as a user row right after the command's own `<command-name>` row, /compact's past session.append. So it is
// read back from the end of the conversation, where it is the last row (one that isn't last belongs to an earlier
// run, or to the person's). A line Claude stores as a notice, such as /compact's "Error: No messages to compact" on
// a session with no messages, never reaches the mod.
const COMMAND_ROW = /^\s*<command-name>\/([^<\s]+)<\/command-name>/
const OUTPUT_ROW = /^\s*<local-command-(stdout|stderr)>([\s\S]*)<\/local-command-\1>\s*$/
const ANSI = /\x1b\[[0-9;]*[A-Za-z]/g

function conversation(rows: readonly { role: string; text: string }[]) {
  // FNV-1a over every row, so a rewrite (compaction) counts as a change as well as a new row.
  let hash = 0x811c9dc5
  for (const row of rows) {
    for (const part of [row.role, row.text]) {
      for (let i = 0; i < part.length; i++) hash = Math.imul(hash ^ part.charCodeAt(i), 0x01000193)
      hash = Math.imul(hash ^ 0x1f, 0x01000193)
    }
  }
  return `${rows.length}:${hash >>> 0}`
}

// Which command a stored row starts: `/compact args` (a /compact's prompt row) or `<command-name>/name</command-name>`.
const PROMPT_ROW = /^\/([^\s/]+)(?:\s|$)/
// The run's id when the row is the command mv2 ran for it.
function noteCommand(stored: string, origin: { kind: string; name?: string }): string | undefined {
  const name = COMMAND_ROW.exec(stored)?.[1] ?? PROMPT_ROW.exec(stored.trim())?.[1]
  if (name === undefined) return undefined
  if (origin.kind === "plugin" && origin.name === "multiverse") {
    const watch = watching.find((w) => w.name === name && !w.started)
    if (watch !== undefined) watch.started = true
    return watch?.id
  }
  // Once a compaction returns, Claude 2.1.333 and newer put the /compact's own rows through session.append again, its
  // name row as `unclassified`, whoever ran it. Who ran it is known by then from the `/compact` row before it. Only
  // for /compact: another command's unclassified row can be the person's own run of it.
  if (name === "compact" && origin.kind === "unclassified") return undefined
  for (const watch of watching) if (watch.name === name) watch.contested = true
  return undefined
}

async function storedLine($: EngineInterface, name: string, watch: Watch): Promise<{ output?: string; error?: string } | undefined> {
  const rows = await $.session.messages()
  // Checked after the read: a later run handed over while it was pending may already have stored its line.
  if (!watch.started || watch.contested || watch.overtaken || watch.before === undefined ||
      conversation(rows) === watch.before) return undefined
  const [named, printed] = [rows.at(-2), rows.at(-1)]
  if (named?.role !== "user" || printed?.role !== "user" || COMMAND_ROW.exec(named.text)?.[1] !== name) return undefined
  const line = OUTPUT_ROW.exec(printed.text)
  if (!line) return undefined
  const shown = (line[2] ?? "").replace(ANSI, "").trim()
  if (line[1] === "stderr") return { error: shown || "Claude reported an error" }
  return shown ? { output: shown } : undefined
}
const startsWith = (text: string, name: string) => text.includes(`<command-name>/${name}</command-name>`)

// mv2 slash's records: the adapter removes a list's once it has read it; a run's it reads and core keeps the outcome,
// so they are kept as prune.ts keeps the mod's records, as the prompts' end records are.
const COMMAND_RECORD = /^[0-9a-f-]{36}\.json$/
let commandsSincePrune = PRUNE_EVERY  // a load's first record prunes, so a folder left long grows no further

async function commandRecord($: EngineInterface, id: string, record: Record<string, unknown>) {
  const directory = await $.env.get("MV2_AGENT_DIR")
  if (!directory) return
  const at = await $.clock.now()
  await $.fs.write(`${directory}/claude-commands/${id}.json`, JSON.stringify({ id, ...record, at }) + "\n")
  if (++commandsSincePrune >= PRUNE_EVERY) {
    commandsSincePrune = 0
    await prune($, `${directory}/claude-commands`, COMMAND_RECORD)
  }
}

// Claude's own list of the commands the person can run now, for `mv2 slash AGENT --list`. Answered at once.
async function listCommands($: EngineInterface, message: Message) {
  if (message.id === undefined) return
  const commands = (await $.command.list()).map((c) => ({ name: c.name, description: c.description, source: c.source,
    plugin: c.plugin ?? null }))
  await commandRecord($, message.id, { state: "listed", commands })
}

// The runs whose record mv2 reads only at once (a rename: core reports one that waits for a turn's end as
// unconfirmed). Left, nobody would read or remove it, so it goes when the session ends. Kept for each end, as a
// /clear may end one session while a rename queued before it is still to write its record.
const transient = new Set<string>()

// Run one command for mv2, as if the person typed it: Claude queues it until the session is idle, in the same queue as
// follow-ups. Only a name exactly as Claude lists it runs, so an alias the list doesn't show (`quit` runs /exit) never
// does; a plugin's own command.run hook doesn't see its own runs, so this check is the mod's only one. The check runs in
// the lane, so the command enters Claude's queue before anything mv2 sent after it.
function runCommand($: EngineInterface, message: Message) {
  const id = message.id
  if (id === undefined) return
  inLane(async () => {
    let request: { command?: unknown; args?: unknown; transient?: unknown }
    try {
      request = JSON.parse(message.text) as { command?: unknown; args?: unknown; transient?: unknown }
    } catch {
      return commandRecord($, id, { state: "refused", reason: "The command request could not be read" })
    }
    const name = typeof request.command === "string" ? request.command : ""
    const args = typeof request.args === "string" ? request.args : ""
    if (request.transient === true) transient.add(id)
    if (MANAGED.has(name)) return commandRecord($, id, { state: "refused", reason: `mv2 manages /${name}` })
    if (!(await $.command.list()).some((c) => c.name === name)) {
      return commandRecord($, id, { state: "refused", reason: `/${name} is not a command in this session` })
    }
    const watch: Watch = { name, prompted: false, id }
    for (const earlier of watching) if (earlier.name === name) earlier.overtaken = true
    watching.push(watch)
    try { watch.before = conversation(await $.session.messages()) } catch { /* no snapshot: no line is read back */ }
    // Called here, in the lane; not awaited, so a run waiting for the session to be idle doesn't hold the lane.
    const run = $.command.run({ command: name, args })
    // A record that can't be written (the session already gone) leaves the run unknown to core; nothing to retry.
    void finish($, id, name, watch, run).catch(() => {})
  })
}

async function finish($: EngineInterface, id: string, name: string, watch: Watch, run: Promise<{ text?: string }>) {
  try {
    const result = await run
    // A command that printed nothing answers with "" (Claude 2.1.316) or no text at all.
    const answered = typeof result.text === "string" && result.text !== "" ? result.text : undefined
    let stored = answered === undefined ? await storedLine($, name, watch) : undefined
    if (answered === undefined && stored === undefined && !watch.prompted) {
      // No output yet and no turn: wait briefly for one, which a prompt starts as its run resolves, and for an
      // on-screen command's line, which /compact stores just after its run resolves.
      await new Promise<void>((resolve) => {
        watch.seen = resolve
        $.clock.after(PROMPT_WINDOW_MS, resolve)
      })
      if (!watch.prompted) stored = await storedLine($, name, watch)
    }
    // A stored error line means the command failed, though its run resolved.
    if (stored?.error !== undefined) {
      await commandRecord($, id, { state: "failed", reason: stored.error.slice(0, 500) })
      return
    }
    const shown = answered ?? stored?.output
    const output = shown !== undefined ? shown.slice(0, OUTPUT_LIMIT) : null
    const model = await $.session.model()
    // Claude has no call that reads the session's effort; /effort saves it under the model in the person's settings,
    // so that is read back for /effort alone. Nothing else reports one.
    let effort: string | undefined
    if (name === "effort") {
      const saved = await $.settings.read({ key: "modelSettings" }) as Record<string, { effortLevel?: unknown } | undefined> | undefined
      const level = saved?.[model]?.effortLevel
      if (typeof level === "string") effort = level
    }
    // Somebody else ran the same command while this one waited (or mv2 did again), so any line may be theirs.
    const unclear = output === null && !watch.prompted && (watch.contested === true || watch.overtaken === true)
    await commandRecord($, id, { state: "ran", text: output, prompted: watch.prompted && output === null, model,
      ...(unclear ? { unclear } : {}),
      ...(effort !== undefined ? { effort } : {}), session_id: await $.session.id() })
  } catch (error) {
    // The private record keeps a bounded reason; the screen's log never shows it (it may echo the command's text).
    await commandRecord($, id, { state: "failed", reason: String(error instanceof Error ? error.message : error).slice(0, 500) })
  } finally {
    watching.splice(watching.indexOf(watch), 1)
  }
}

function text(content: readonly { type: string; text?: unknown }[]): string {
  return content.map((block) => block.type === "text" ? String(block.text) : "").join("\n")
}

export const register: Register = (on) => {
  registerUsage(on)

  registerMultiverse(on)

  on("session.end", async ($, e, next) => {
    const result = await next(e)
    const directory = await $.env.get("MV2_AGENT_DIR")
    if (directory) await remove($, [...transient].map((id) => `${directory}/claude-commands/${id}.json`))
    return result
  })

  on("session.start", async ($, e, next) => {
    // A /clear while this hook waits makes what it would reset the new conversation's: the turn state stays.
    const epoch = clears
    const result = await next(e)
    // Before this load registers the bridge, which is how a later load of this launch knows it is a reload.
    const again = await reloaded($)
    queueComplete = !again
    const firstTask = queueComplete && (await $.env.get("MV2_FIRST_TASK")) === "1"
    if (clears === epoch) storedLoaded(firstTask, sessionId, again)
    // A hot reload under mv2: a launch with an earlier load (with no launch or agent folder, reloaded() says yes too).
    const [directory, launch] = await Promise.all([$.env.get("MV2_AGENT_DIR"), $.env.get("MV2_LAUNCH_ID")])
    if (again && clears === epoch && directory && launch) {
      statusHeld = true
      $.clock.after(TURN_ROWS_WAIT_MS, () => { statusHeld = false; void report($) })
      recovering = new Promise<void>((resolve) => {
        $.clock.after(TURN_ROWS_WAIT_MS, resolve)
        recoverAttempts($).catch(() => {}).finally(resolve)
      }).finally(() => { recovering = undefined })
    }
    queueChanged($)
    void report($)
    void sweep($).then(() => report($)).catch(() => {})  // a session already gone has nothing to sweep
    void $.session.id().then((id) => {  // never over a later /clear's id
      if (clears !== epoch) return
      sessionId = id
      storedLoadedIn(id)
    }, () => {})
    $.command.register({ name: NAME, description: DESCRIPTION, argumentHint: HINT, immediate: true })
      .catch((error: unknown) => $.ui.log(`multiverse: could not register /${NAME}: ${String(error)}`))
    // A new session (or a reload) knows nothing of what is on screen or on disk.
    statusTimer?.cancel()
    watched.clear()
    shown = undefined
    statusConfig = defaultConfig()
    Object.assign(statusFacts, { agent: undefined, universe: undefined, phase: undefined, summary: undefined, inbox: 0 })
    configText = undefined
    declared = []
    for (const name of Object.keys(itemTexts)) delete itemTexts[name]
    statusTimer = $.clock.every(REFRESH_MS, () => { void refreshStatus($) })
    void refreshStatus($)
    return result
  })

  // Before a /clear or a /resume moves this process on: the conversation it leaves hands its edges to core (its
  // running turn's end, still being proved, included), and a move into it still pending is recorded first.
  on("classic.SessionEnd", async ($, e, next) => {
    const leaving = sessionId
    if (!SWITCH_ENDS.has(e.reason) || leaving === undefined) return next(e)
    // Side by side with the hooks beneath (the person's own among them): Claude's cut-off covers them all.
    const [result] = await Promise.all([next(e), handedOver($, leaving)])
    return result
  })

  on("classic.SessionStart", async ($, e, next) => {
    const result = await next(e)
    if (!SWITCHES.has(e.source)) return result
    // A /resume or a fork moves only from a conversation the mod knows to another one. Claude also raises SessionStart
    // with source resume as a resumed launch starts (every wake, every mv2 resume), before the mod knows its
    // conversation or naming the one it knows: nothing moves, and the turn state, the wake's startup marker with it,
    // must stay as session.start leaves it.
    if (e.source !== "clear" && (sessionId === undefined || !e.session_id)) return result
    // The conversation the mod is already in: nothing moves. A wake's own start names it, and so does a start heard
    // again, which Claude 2.1.334 sends a plugin that finished loading late. Taken as a switch, it would report the rows
    // of a call that hasn't started yet, and the call's start would then lose its input.
    if (sessionId !== undefined && e.session_id === sessionId) return result
    const previous = sessionId
    storedSwitchedFrom(previous)
    if (previous !== undefined) quietFlush($, previous, true)  // the old conversation's rows go before its move
    sessionId = e.session_id
    clears += 1
    if (previous && e.session_id && previous !== e.session_id) {
      const session = e.session_id
      recorded ??= previous  // the conversation core had before this load's first /clear
      moving.add(session)
      newest = session
      const reason = e.source
      moves = moves.then(() => moved($, previous, session, reason), () => moved($, previous, session, reason))
    }
    void report($)
    queueChanged($)  // the queue file names the conversation
    return result
  })

  on("turn.start", async ($, e, next) => {
    if (e.agentId === undefined) {
      starts += 1  // on entry: a turn.complete still in Claude's part sees that a turn (a continuation too) began since
      const boundary = storedNewest()  // the inputs this call takes in: the rows stored before it
      if (sessionId !== undefined) {  // rows stored between calls go in this call's report
        quietTimers.get(sessionId)?.cancel()
        quietTimers.delete(sessionId)
      }
      // A command mv2 ran that expanded into a prompt starts its turn under its own name.
      const watch = watching.find((w) => !w.prompted && startsWith(e.text, w.name))
      if (watch !== undefined) {
        watch.prompted = true
        watch.seen?.()
      }
      turnRunning = true
      turnKnown = true
      takenBeforeTurn = pending()
      // A /clear while the session is looked up: core's switch takes the old conversation's rows from its file.
      const epoch = clears
      const session = await sessionNow($)
      if (clears === epoch) {
        // A row still being stored as the call starts is waited for, within the bound; the status goes meanwhile. A
        // call that takes in no input (Claude continues on its own) is a plain report.
        const place = storedQueue(session, { starting: storedTakesInput(session, boundary), upTo: boundary })
        if (place !== undefined) void prove($, place)
      }
      void report($)
      void refreshStatus($)
    }
    return next(e)
  })

  on("turn.complete", async ($, e, next) => {
    // The call this hook ends, and the conversation it was in, are the ones current as it is entered. Its report takes
    // its place now, before Claude's own part runs, so a call started meanwhile goes after it; its range is drawn once
    // Claude's part has returned (rows it stores for the call come until then, inputs queued behind the call after),
    // and its bound runs from here.
    const epoch = clears
    const begun = starts
    const place = e.agentId === undefined
      ? storedQueue(sessionId, { ending: endingOf("reason" in e ? e.reason : undefined, e.isAborted), open: true })
      : undefined
    if (place !== undefined) void prove($, place)
    let result
    try { result = await next(e) } finally { if (place !== undefined) storedBound(place) }
    // A /clear or a call start (a continuation too) came while it waited: what runs now is left alone.
    if (e.agentId === undefined && (clears !== epoch || starts !== begun)) return result
    if (e.agentId === undefined) {
      turnRunning = false
      turnKnown = true
      if (e.isAborted) interrupted = true
      const still = pending()
      for (const entry of takenBeforeTurn) {
        if (still.includes(entry)) void refuse($, entry, "Claude ended a turn without storing it", false)
      }
      takenBeforeTurn = []
      expireLater($, pending())
      // A session still idle a moment after a turn end holds nothing queued (Claude starts what it queued as soon as
      // a turn ends), so the messages marked unsure by then stop counting as possibly held.
      $.clock.after(QUEUE_SETTLE_MS, () => {
        if (!idle()) return
        let republish = !queueComplete
        queueComplete = true
        for (const entry of waitingRows) {
          if (entry.refused === "unsure" && !entry.settled) {
            entry.settled = true
            republish = true
          }
        }
        if (republish) queueChanged($)
      })
      // An ended turn has closed its prompts and questions. A command's dialog is the command's, not the turn's (an
      // immediate command runs mid-turn): it ends when the dialog closes or the command does.
      // A background subagent's prompt isn't the turn's: its call's end closes it, and it waits on the person meanwhile.
      closeAll($, e.isAborted ? "interrupted" : "turn_ended", true)
      const running = subagentKeys()
      for (const key of [...waiting.keys()]) if (!key.startsWith("dialog:") && !running.has(key)) waiting.delete(key)
      asked.clear()
      void report($)
      void refreshStatus($)
    }
    return result
  })

  // A question tool waits on the person for as long as its call runs; any
  // call that finishes has left its permission prompt.
  on("tool.call", async ($, e, next) => {
    const id = e.tool_use_id
    if (id !== undefined && QUESTIONS.has(e.tool)) {
      waiting.set(`question:${id}`, e.tool)
      void report($)
    }
    try {
      return await next(e)
    } finally {
      settle($, id, e.tool)
    }
  })

  // `ask` may open a permission prompt for this call, or the mode settles it.
  on("tool.check", async ($, e, next) => {
    const verdict = await next(e)
    if (verdict.decision === "ask" && e.tool_use_id !== undefined) {
      asked.set(e.tool_use_id, { tool: e.tool, reason: verdict.reason, input: canonical(e.input) })
    }
    return verdict
  })

  // The prompt is open: it belongs to the asked call with its tool and input, when exactly one has them (two
  // identical calls asked at once can't be told apart). The rest of the chain (the person's own hooks) answers
  // first; one it leaves undecided is published for mv2 and held until mv2 answers or it closes.
  on("classic.PermissionRequest", async ($, e, next) => {
    const input = canonical(e.tool_input)
    const matches = [...asked].filter(([, a]) => a.tool === e.tool_name && a.input === input)
    const found = matches.length === 1 ? matches[0] : undefined
    const id = found?.[0]
    if (id !== undefined) asked.delete(id)
    prompts += 1
    const key = `permission:${id ?? `unmatched-${prompts}`}`
    waiting.set(key, e.tool_name)
    void report($)
    const below = await next(e)
    if (below?.decision !== undefined) return below
    // Its open goes once it is published, and whatever ended it goes with the report after it.
    const decided = await holdPrompt($, e, below, { toolUseId: id, key, reason: found?.[1].reason }, next.signal, () => void report($))
    void report($)
    return decided
  })

  // A command's own dialog waits on the person for as long as it is open; the command's run lasts until it closes.
  on("command.run", async ($, e, next) => {
    dialogs += 1
    const key = `dialog:${dialogs}`
    const stop = watch(async () => dialogIn(await $.prompt.fill({ text: "", mode: "insert" })),
      (ms, run) => $.clock.after(ms, run), (open) => {
        if (open) waiting.set(key, e.command)
        else waiting.delete(key)
        void report($)
      })
    try {
      return await next(e)
    } finally {
      stop()
      if (waiting.delete(key)) void report($)
    }
  })

  // The permission mode once an allowed call ran, for its prompt's end record: what the person chose in Claude's own
  // dialog shows only in it. Waited for, so it is in before Claude stores the call's result.
  // classic.PostToolUse is usage.ts's: registerUsage calls modeAfter for it.
  on("classic.PostToolUseFailure", async ($, e, next) => {
    await observedMode($, e.tool_use_id, e.permission_mode)
    return next(e)
  })

  on("classic.SubagentStop", async ($, e, next) => {
    for (const key of closeSubagent($, e.agent_id)) waiting.delete(key)
    void report($)
    return next(e)
  })

  on("classic.PermissionDenied", async ($, e, next) => {
    settle($, e.tool_use_id, undefined, "denied")
    return next(e)
  })

  // An approved Bash call draws its progress row once it runs.
  on("ui.render", { component: "ToolProgress" }, async ($, e, next) => {
    if (waiting.has(`permission:${e.props.tool_use_id}`)) settle($, e.props.tool_use_id, undefined, "person")
    return next(e)
  })

  on("classic.Elicitation", async ($, e, next) => {
    const key = `elicitation:${e.elicitation_id ?? e.mcp_server_name}`
    waiting.set(key, e.mcp_server_name)
    void report($)
    // Listed for the person, never held: holding it would keep Claude from drawing the form. One another hook
    // answers is closed again by its ElicitationResult.
    void form($, key, e).then(() => report($)).catch(() => {})  // a session already gone has nothing to list
    return next(e)
  })

  on("classic.ElicitationResult", async ($, e, next) => {
    const key = `elicitation:${e.elicitation_id ?? e.mcp_server_name}`
    // How the person answered the form, the only thing of it Claude tells: never its contents.
    closeKeys($, [key], "person", FORM_ACTIONS.has(e.action) ? { action: e.action } : {})
    waiting.delete(key)
    void report($)
    return next(e)
  })

  on("session.receive", { origin: { kind: "peer" } }, async ($, e, next) => {
    const message = tagged(e.text)
    if (message === undefined) return next(e)
    // Every tagged message waits for the one version read before it enters the lane, so mv2's entries keep the order
    // they reached the mod, a command sent just after a steer included, while the first read of a load is in flight.
    const join = await steersJoin($)
    if (message.mode === "command" || message.mode === "commands") {
      // A hook must not wait on its own run: leave it first. Never shown to the model. The log names the run only:
      // an error may echo the command's arguments.
      $.clock.after(0, () => {
        if (message.mode === "command") return runCommand($, message)
        listCommands($, message).catch(() => $.ui.log(`multiverse: command list for mv2 not written (${message.id ?? "no id"})`))
      })
      return { consumed: "Multiverse command taken by the multiverse plugin" }
    }
    if (message.mode === "ask") {
      // The fork may take a while; leave the hook first.
      $.clock.after(0, () => {
        answer($, message).catch((error) => $.ui.log(`multiverse: question not answered: ${String(error)}`))
      })
      return { consumed: "Multiverse question answered by the multiverse plugin" }
    }
    if (!interrupted && (join || message.mode === "follow-up" || idle())) {
      submit($, message, join)
      return { consumed: "Multiverse message submitted by the multiverse plugin" }
    }
    const entry = hold($, message, "queued")
    if (idle()) expireLater($, [entry])
    // Below 2.1.333: queued at `next` as its clean text, it merges at the next tool result (or prompt.submit below
    // submits it if none takes it).
    if (!interrupted) return next({ ...e, text: message.text })
    // After an interruption it joins Claude's queue as a peer prompt beside mv2's commands, and only this hook can put
    // it there: it goes in after the lane's earlier entries (a command still being checked against Claude's list,
    // never a command's run, which waits for the session), and later entries wait until it has gone in.
    const earlier = lane
    let admitted: () => void = () => {}
    const admission = new Promise<void>((resolve) => { admitted = resolve })
    inLane(() => admission)
    try {
      const inOrder = await Promise.race([earlier.then(() => true),
        new Promise<boolean>((resolve) => { $.clock.after(ADMIT_WAIT_MS, () => resolve(false)) })])
      if (!inOrder) {
        // Queued now, it would run before the earlier command: never overtake. Kept out of Claude's queue and reported
        // not delivered, so mv2 deliver --retry sends it again.
        forget($, entry)
        void refuse($, entry, `an earlier mv2 command was still being checked after ${ADMIT_WAIT_MS / 1000} s, and this message would have run before it`)
        return { consumed: "Multiverse message held back to keep mv2's order" }
      }
      return await next({ ...e, text: message.text })
    } finally {
      // Claude queues it once this hook has returned.
      $.clock.after(0, admitted)
    }
  })

  // A compaction stores its boundary and summary, and a /compact its output, without session.append: once it returns
  // (worked or failed), the conversation's file up to its last row is reported. A manual one that failed may leave its
  // /compact no output to end it, so the report says how it ended (core lets an output stored for it win): Esc aborts
  // its request ("API Error: Request was aborted."), anything else failed it. One with nothing to compact raises no
  // session.compact, and its stderr output ends its command.
  on("session.compact", async ($, e, next) => {
    if (e.agentId !== undefined) return next(e)
    let failed: StoredEnding | undefined
    try {
      return await next(e)
    } catch (error) {
      failed = /aborted/i.test(String(error)) ? "interrupted" : "error"
      throw error
    } finally {
      // Esc on /compact, whichever plugin compacts: Claude's own compaction fails, another's may end with a reason
      // instead. An automatic one inside a turn ends that turn, and one nobody watches can be dropped by Claude itself.
      if (e.trigger === "manual" && stopped(next)) interrupted = true
      const commandEnding = e.trigger === "manual" ? failed : undefined
      const place = storedQueue(sessionId, { scope: "file", ...(commandEnding ? { commandEnding } : {}) })
      if (place !== undefined) void prove($, place)
    }
  })

  on("session.append", async ($, e, next) => {
    // A main row's place in storage order is taken as it arrives, and its conversation then if known: a report waits
    // for the rows admitted up to its boundary, Claude storing a call's last rows just before turn.complete.
    const epoch = clears
    // An input: a prompt, or a row from an outside origin (a typed command or skill, a slash run's, a steer). A command
    // row Claude's engine stores itself (a local command's, run between calls or, when immediate, at a call's end
    // between its reply and its turn_duration row) is no input a call takes in, so it doesn't end a call's range.
    const input = e.door === "prompt" || OUTSIDE.has(e.origin.kind)
    const ticket: Ticket | undefined = e.agentId === undefined ? storedAdmit(sessionId, input) : undefined
    try {
    const stored = text(e.message.content)
    if (e.agentId === undefined && e.door === "note" && e.origin.kind === "engine" && stored.startsWith(INTERRUPTED_NOTE)) interrupted = true
    // A command mv2 ran: core joins the turn to its slash record by the run's id.
    const run = e.agentId === undefined && watching.length > 0 ? noteCommand(stored, e.origin) : undefined
    // Every main row is noted once stored, with the mv2 delivery attempt (or run) it was matched to.
    const noted = async (result: Awaited<ReturnType<typeof next>>, attempt?: string) => {
      if (ticket !== undefined) {
        const uuid = uuidOf(result)
        // A row that arrived before its session id was known is the conversation's it was stored in.
        const session = ticket.session ?? (clears === epoch ? await sessionNow($) : undefined)
        storedNoted(ticket, session, uuid, attempt ?? run, { door: e.door, origin: e.origin.kind })
        // A row admitted before the running call started is in that call's report already.
        if (uuid !== undefined && session !== undefined && storedFresh(session)) {
          if (!turnRunning || attempt !== undefined || run !== undefined || OUTSIDE.has(e.origin.kind)) quietRows($, session)
        }
      }
      return result
    }
    // Claude's recorded rendering: its peer wrapper around our text, mid-turn or (after an interruption) as a turn
    // of its own.
    // A row is ours by holding the text of a message the mod sent that way, or by an older mod's tag around it
    // (rowMessage says which, when both fit). A queued steer is a peer row and a submitted prompt the multiverse
    // plugin's, so neither kind takes the other's row.
    const submitted = e.origin.kind === "plugin" && "asUser" in e.origin && e.origin.asUser &&
      "name" in e.origin && e.origin.name === "multiverse"
    const found = e.origin.kind === "peer" ? rowMessage(stored, "queued") : submitted ? rowMessage(stored, "submitted") : undefined
    const message = found?.message
    if (e.origin.kind === "peer" && message !== undefined) {
      const known = waitingFor(message.id)
      if (known !== undefined) forget($, known)
      const shown = await aged($, message.text, message.sent)
      const first = e.message.content.findIndex((block) => block.type === "text")
      const reminder = stored.trimStart().startsWith("<system-reminder>")
      const content = e.message.content.flatMap((block, index) => block.type !== "text" ? [block]
        : index === first ? [{ ...block, text: reminder ? `<system-reminder>\n${shown}\n</system-reminder>` : shown }]
        : [])
      const result = await next({ ...e, message: { ...e.message, content } })
      await receipt($, message, e.message.name === "queued_command" ? "mid-turn" : "peer-prompt", uuidOf(result),
        ticket?.session ?? (clears === epoch ? await sessionNow($) : undefined))
      return await noted(result, message.id)  // awaited: the ticket is released only once the row is noted
    }
    if (submitted && found !== undefined && message !== undefined) {
      const known = waitingFor(message.id)
      if (known !== undefined) forget($, known)
      const { sent } = message
      // An older mod's envelope comes off, once: its opening at the start of the first text block and its closing at
      // the end of the last, so a tag the message itself mentions stays; a clean prompt has none to strip. The age
      // goes on the sender line, in the first text block; every other block stays exactly as it was.
      const texts = e.message.content.flatMap((part, index) => part.type === "text" ? [index] : [])
      const first = texts[0] ?? -1
      const last = texts[texts.length - 1] ?? -1
      const strip = (part: string, index: number) => {
        if (!found.enveloped) return part
        const opened = index === first ? part.replace(OPENING, "") : part
        return index === last && opened.endsWith("<</MV2>>") ? opened.slice(0, -"<</MV2>>".length) : opened
      }
      const block = e.message.content[first]
      const before = block !== undefined && block.type === "text" ? strip(String(block.text), first) : undefined
      // A steer stored mid-turn is Claude's queued command, its text inside Claude's own wrapper.
      const aging = before?.includes(message.text) ? await aged($, message.text, sent) : undefined
      const shown = before === undefined ? undefined : aging !== undefined ? before.replace(message.text, () => aging)
        : await aged($, before, sent)
      const content = e.message.content.map((part, index) => part.type !== "text" ? part
        : index === first && shown !== undefined ? { ...part, text: shown } : { ...part, text: strip(String(part.text), index) })
      const result = await next({ ...e, message: { ...e.message, content } })
      await receipt($, message, "prompt", uuidOf(result), ticket?.session ?? (clears === epoch ? await sessionNow($) : undefined))
      return await noted(result, message.id)  // awaited: the ticket is released only once the row is noted
    }
    return await noted(await next(e))
    } finally {
      if (ticket !== undefined) storedNoted(ticket, undefined, undefined, undefined)  // an append that failed: released
    }
  })

  // Older history stored the tags inside Claude's wrapper.
  on("prompt.attachment", { type: "queued_command" }, async ($, e, next) => {
    const message = enveloped(e.text)  // a clean message quoting a tag reaches the model whole
    return message === undefined ? next(e) : { text: message.text }
  })

  // The person's own input at the terminal lifts Claude's refusal of a plugin's prompt. (Other input may not;
  // staying on the peer route costs nothing, and a refusal would set it again.)
  on("prompt.submit", { origin: { kind: "composer" } }, async ($, e, next) => {
    interrupted = false
    return next(e)
  })

  // Below 2.1.333: a steer queued mid-turn that no tool result took would start its own turn as a wrapped peer prompt.
  on("prompt.submit", { origin: { kind: "peer" } }, async ($, e, next) => {
    if (e.turnId !== undefined) return next(e)
    const message = rowMessage(e.text, "queued")?.message  // as in session.append
    if (message === undefined) return next(e)
    // After an interruption Claude would refuse the submitted copy; the peer prompt itself runs.
    if (interrupted) return next(e)
    const known = waitingFor(message.id)
    if (known !== undefined) forget($, known)
    submit($, { ...message, mode: "steer" }, false)
    return { drop: "Multiverse message submitted by the multiverse plugin" }
  })
}
