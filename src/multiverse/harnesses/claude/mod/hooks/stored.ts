// The main conversation's stored rows, for core's turn events (index.ts sends them with its status reports). Core
// groups the rows into turns with the transcript reader and derives the events from them (runtime/stored_turns.py):
// the plugin decides no turn, reads no row's text and knows no layout. It says only which rows are in the transcript
// file, at Claude's own boundaries:
// - `starting`: a main engine call started (it covers every input stored before it, each a turn of its own);
// - `ending`: a call ended, and how: finished, interrupted (Esc) or error; `command_ending`: a manual compaction
//   failed (interrupted when Esc aborted it, else error), so its /compact's command may have no output to end it;
// - an outside input stored while a call runs (a steer, a queued command, a typed prompt), rows stored between calls
//   (a local command's), a compaction's return, and a conversation the agent is switching away from.
// Each report names `through`, the last row of its range in the file; where its range starts: `first`, the first row
// this load noted in the conversation, on its first report, else `since`, the previous report's `through` (core
// covers from there, or after its own last covered row, whichever is later); `reload` on the first report of the
// conversation a load started in when the launch had an earlier load (a hot reload: core may go on from its own last
// covered row of that launch, rows stored while no plugin noted them included); and the mv2 delivery attempts (or
// slash runs) the plugin matched rows of its range to, and on that marked report also those an earlier load's receipts
// name for rows this load didn't note (`recover`), so core attributes the rows it derives for the reload's window. Rows are ordered by when their append was entered (`seq`), the order
// Claude stores them in.

// A report whose range isn't proved yet holds its place (no `event`): the reports after it wait behind it, so core
// never sees them out of order. index.ts sends only up to the first such place. An ending keeps the agent working
// until it is sent (`holds`), so idle never goes before it.
// `boundary`: the last row admission its range covers; `scope` 'file': its range ends at the file's last row, rows
// Claude stores without session.append (a compaction's) included.
// An ending's range is open (`from`: as turn.complete was entered): it holds the rows the call stores up to the first
// input admitted after that (Claude can store an input queued behind the call before its own part of turn.complete
// returns, and a call's turn_duration row after), and is drawn once it is proved after Claude's part returned
// (`released`), or when the conversation's next report is queued.
export type Report = { session: string; boundary?: number; scope: 'noted' | 'file'; starting?: boolean;
  ending?: Ending; commandEnding?: Ending; holds?: boolean; event?: Record<string, unknown>; from?: number;
  released?: boolean }
export type Ending = 'finished' | 'interrupted' | 'error'
export const reports: Report[] = []

type Row = { uuid: string; seq: number; attempt?: string; sent?: boolean }
// A conversation's rows noted this load (in admission order); the last `through` its reports were sent with, in order
// (`chained`); the newest boundary a queued report covers.
type Conversation = { rows: Row[]; chained?: string; queued: number }

let seq = 0
const conversations = new Map<string, Conversation>()
// Appends entered and not finished yet. A row's conversation can be unknown as it arrives (its session id still
// being looked up); a report waits for those too.
const inflight = new Map<number, Ticket>()
// Rows entered as inputs (a prompt, an outside origin), by admission: a call that takes in none is one
// Claude continues on its own. `inputLog` keeps them in order for an open ending's range, the newest INPUT_LOG.
const inputs = new Map<number, string | undefined>()
const inputLog: Ticket[] = []
const INPUT_LOG = 1024
let task = false                    // the next composer prompt this load notes is the launch's startup input
// A load after another one of the same launch marks the first report of the conversation it started in (`reloadIn`,
// once known: as the load starts, when its id is looked up, or the one a first switch leaves).
let reload = false
let reloadIn: string | undefined
// The deliveries an earlier load's receipts name, by row, for the reload's marked report (recover()).
let recovered: { session: string; attempts: Record<string, string> } | undefined
let taskRow: { uuid: string; seq: number; session: string } | undefined
let wakes: (() => void)[] = []      // proofs waiting for a row to be noted

function conversation(session: string): Conversation {
  let found = conversations.get(session)
  if (found === undefined) conversations.set(session, found = { rows: [], queued: 0 })
  return found
}

function wake() {
  const waiting = wakes
  wakes = []
  for (const resolve of waiting) resolve()
}

export function onNoted(resolve: () => void) {
  wakes.push(resolve)
}

// A load starts with nothing noted. On the first load, MV2_FIRST_TASK marks a CLI task or wake prompt; a reload never
// marks one. `session`: the conversation the load starts in, whose rows from before it core never replays.
export function loaded(firstTask: boolean, session: string | undefined, reloading = false) {
  reload = reloading
  reloadIn = session
  recovered = undefined
  conversations.clear()
  inflight.clear()
  inputs.clear()
  inputLog.length = 0
  reports.length = 0
  taskRow = undefined
  task = firstTask
  if (session !== undefined) conversation(session)
}

// The conversation the load started in, learnt after the load began.
export function loadedIn(session: string) {
  if (reload && reloadIn === undefined) reloadIn = session
}

// After a hot reload: the deliveries an earlier load of the launch stored rows for in `session`, by row, from its
// receipts. The marked report carries those for rows this load didn't note itself, each delivery once.
export function recover(session: string, attempts: Record<string, string>) {
  recovered = { session, attempts }
}

// A switch away from `previous`: a load's conversation still unknown is the one it leaves, or none (no mark then).
export function switchedFrom(previous: string | undefined) {
  if (!reload || reloadIn !== undefined) return
  if (previous !== undefined) reloadIn = previous
  else reload = false
}

// A main row's append was entered: its place in storage order, its conversation when known by then, and whether it
// is an input.
export type Ticket = { seq: number; session?: string }

export function admit(session: string | undefined, input = false): Ticket {
  const ticket = { seq: ++seq, session }
  inflight.set(ticket.seq, ticket)
  if (input) {
    inputs.set(ticket.seq, session)
    inputLog.push(ticket)
    if (inputLog.length > INPUT_LOG) inputLog.shift()
  }
  return ticket
}

// Whether the conversation took in an input row up to `upTo` that no queued report covers yet: a call's start is a
// `starting` report only then.
export function takesInput(session: string | undefined, upTo: number): boolean {
  if (session === undefined) return false
  const after = conversation(session).queued
  for (const [at, from] of inputs) if (at > after && at <= upTo && (from === undefined || from === session)) return true
  return false
}

// Its append finished, in `session` (the one it arrived in, looked up if it wasn't known): the row is noted with the
// attempt it was matched to, if any. A row with no id (a failed append), or no conversation, is only released.
export function noted(ticket: Ticket, session: string | undefined, uuid: string | undefined, attempt: string | undefined,
  input?: { door: string; origin: string }) {
  if (!inflight.delete(ticket.seq)) return  // noted already: a later release changes nothing
  ticket.session ??= session  // its conversation, for an open ending's range
  if (inputs.has(ticket.seq)) {
    if (uuid === undefined || session === undefined) inputs.delete(ticket.seq)
    else inputs.set(ticket.seq, session)
  }
  if (session !== undefined && uuid !== undefined) {
    const found = conversation(session)
    // In storage order: appends can finish in another order than they were entered in.
    const row = { uuid, seq: ticket.seq, ...(attempt ? { attempt } : {}) }
    const at = found.rows.findIndex((r) => r.seq > row.seq)
    if (at < 0) found.rows.push(row)
    else found.rows.splice(at, 0, row)
    if (task && input?.door === 'prompt' && input.origin === 'composer') {
      task = false
      taskRow = { uuid, seq: ticket.seq, session }
    }
  }
  wake()
}

export function newest(): number {
  return seq
}

// Queue a report in its place. Its boundary is `upTo` (a turn.start's, drawn as it was entered) or the rows admitted
// so far, unless it is an ending's (`open`), which draws its own once Claude's part of turn.complete has returned.
export function queue(session: string | undefined, how: { starting?: boolean; ending?: Ending; commandEnding?: Ending;
  scope?: 'noted' | 'file'; open?: boolean; upTo?: number } = {}): Report | undefined {
  if (session === undefined) return undefined
  // An earlier ending still open in the conversation ends where this one starts.
  for (const open of reports) if (open.session === session && open.boundary === undefined) settle(open)
  const report: Report = { session, scope: how.scope ?? 'noted', ...(how.open ? { from: seq } : { boundary: how.upTo ?? seq }),
    ...(how.starting ? { starting: true } : {}), ...(how.ending ? { ending: how.ending, holds: true } : {}),
    ...(how.commandEnding ? { commandEnding: how.commandEnding } : {}) }
  reports.push(report)
  if (report.boundary !== undefined) covers(report)
  return report
}

// Claude's part of turn.complete returned: the ending's range can be drawn once proved.
export function bound(report: Report) {
  report.released = true
  wake()
}

// The last admission an open ending's range holds now: up to the first input admitted after turn.complete was
// entered, in its conversation (or one whose conversation isn't known yet), else every row admitted so far.
function rangeEnd(report: Report): number {
  const from = report.from ?? seq
  for (const ticket of inputLog) {
    if (ticket.seq > from && (ticket.session === undefined || ticket.session === report.session)) return ticket.seq - 1
  }
  return seq
}

function rangeLimit(report: Report): number {
  return report.boundary ?? rangeEnd(report)
}

// Draw the report's range, if still open.
export function settle(report: Report) {
  if (report.boundary !== undefined) return
  report.boundary = rangeEnd(report)
  covers(report)
  wake()
}

function covers(report: Report) {
  const found = conversation(report.session)
  found.queued = Math.max(found.queued, report.boundary ?? 0)
  for (const at of [...inputs.keys()]) if (at <= found.queued && inputs.get(at) === report.session) inputs.delete(at)
}

// Whether a call's end in the conversation still has its range open: it covers the rows stored since, once drawn.
export function opening(session: string): boolean {
  return reports.some((r) => r.session === session && r.boundary === undefined)
}

// Whether the conversation has rows noted that no queued report covers yet.
export function fresh(session: string | undefined): boolean {
  if (session === undefined) return false
  const found = conversation(session)
  return found.rows.some((row) => row.seq > found.queued)
}

// Whether the report's range can still grow: an append up to its boundary still being stored.
export function storing(report: Report): boolean {
  if (report.boundary === undefined && !report.released) return true
  const upTo = rangeLimit(report)
  for (const ticket of inflight.values()) {
    if (ticket.seq <= upTo && (ticket.session === undefined || ticket.session === report.session)) return true
  }
  return false
}

export type DiskRecord = { uuid: string }

// The report's `through`: the newest of its noted rows, once the file holds it (Claude writes rows in the order it
// stores them, so the file then holds every earlier one too); a 'file' report's is the file's last row. `complete`:
// the file holds the newest.
export function latest(report: Report, disk: DiskRecord[]): { through: string | undefined; complete: boolean } {
  const newest = newestNoted(report)
  const complete = newest === undefined || disk.some((record) => record.uuid === newest)
  const through = report.scope === 'file' && disk.length > 0 ? disk[disk.length - 1]!.uuid : complete ? newest : undefined
  return { through, complete }
}

// The newest row noted up to the report's boundary: its `through` when the file never proved it in time (core reads
// the file again, within its own bound).
export function newestNoted(report: Report): string | undefined {
  const upTo = rangeLimit(report)
  let newest: string | undefined
  for (const row of conversation(report.session).rows) if (row.seq <= upTo) newest = row.uuid
  return newest
}

// The report is proved: its event, with the attempts of its range's rows not yet sent and, once, the startup input.
// No row to name at all (nothing noted, no file): nothing to report, and its place goes.
export function fill(report: Report, through: string | undefined) {
  settle(report)  // an open ending's range is drawn as it is proved
  if (through === undefined) {
    drop(report)
    return
  }
  const event: Record<string, unknown> = { type: 'stored', through, ending: report.ending ?? null }
  if (report.starting) event.starting = true
  if (report.commandEnding) event.command_ending = report.commandEnding
  report.event = event
}

// What a report carries of its rows, set as it first goes: the deliveries matched to rows of its range not sent yet,
// and the startup input once. As it goes, not as it is proved: reports are proved in any order but go in theirs,
// and a delivery that went with a later report than the first to cover its row would reach core too late.
function carried(found: Conversation, report: Report) {
  const upTo = report.boundary ?? seq
  const attempts: Record<string, string> = {}
  for (const row of found.rows) {
    if (row.seq <= upTo && row.attempt !== undefined && !row.sent) {
      attempts[row.uuid] = row.attempt
      row.sent = true
    }
  }
  report.event!.attempts = attempts
  if (taskRow !== undefined && taskRow.session === report.session && taskRow.seq <= upTo) {
    report.event!.task = taskRow.uuid
    taskRow = undefined
  }
}

export function drop(report: Report) {
  const at = reports.indexOf(report)
  if (at >= 0) reports.splice(at, 1)
}

// The reports one status report carries: the first conversation's in the queue whose move no switch waits for, in
// their order, up to the first still being proved, at most `limit` of them.
// Each report's start is set as it first goes, in order: `since`, the conversation's previous report's `through`, or
// on its first this load, `first`, the first row noted there up to its boundary. A first report with no row noted
// yet (a compaction's, a switch's, right after a load) covers nothing (`since` its own `through`), and the next one
// carries `first`.
export function batch(limit: number, held: ReadonlySet<string> = new Set()): Report[] {
  const session = reports.find((r) => !held.has(r.session))?.session
  const out: Report[] = []
  if (session === undefined) return out
  const found = conversation(session)
  for (const report of reports) {
    if (report.session !== session) continue
    if (report.event === undefined || out.length >= limit) break
    if (!('since' in report.event) && !('first' in report.event)) {
      carried(found, report)
      const through = String(report.event.through)
      const first = found.rows[0]
      if (found.chained === undefined && reload && session === reloadIn) {
        report.event.reload = true
        reload = false
        if (recovered !== undefined && recovered.session === session) {
          const attempts = report.event.attempts as Record<string, string>
          const used = new Set(Object.values(attempts))
          for (const [uuid, attempt] of Object.entries(recovered.attempts)) {
            if (found.rows.some((noted) => noted.uuid === uuid) || uuid in attempts || used.has(attempt)) continue
            attempts[uuid] = attempt
            used.add(attempt)
          }
          recovered = undefined
        }
      }
      if (found.chained !== undefined) report.event.since = found.chained
      else if (first !== undefined && first.seq <= (report.boundary ?? Infinity)) report.event.first = first.uuid
      else report.event.since = through
      if (found.chained !== undefined || 'first' in report.event) found.chained = through
    }
    out.push(report)
  }
  return out
}

// Core has taken them.
export function take(sent: Report[]) {
  for (const report of sent) drop(report)
}

// Whether a report of this conversation is still to reach core.
export function pendingFor(session: string): boolean {
  return reports.some((r) => r.session === session)
}
