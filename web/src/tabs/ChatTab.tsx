import React, { memo, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Lightbox } from '../components/Lightbox'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { mdComponents } from '../components/markdown'
import { api, apiErrorMessage } from '../api'
import { PromptPicker } from '../components/PromptPicker'
import { SkillPicker } from '../components/SkillPicker'
import { ToolBlock } from '../components/ToolBlock'
import { OptionPicker } from '../components/OptionPicker'
import { isVideoSrc, layoutMessage } from '../lib/messageLayout'
import { SessionSelector } from '../components/SessionSelector'
import { UsageBadge } from '../components/UsageBadge'
import { LoadMeter } from '../components/LoadMeter'
import { RuntimeTagChip } from '../components/RuntimeTag'
import {
  useRuntimeProviders, useGlobalAccountId, useSubscriptionIds, buildRuntimeRows, defaultCodexAccount, effectiveRuntimeKey, runtimeName,
  inheritedRuntimeKey, chatIsPinned, publishCurrentChat, clearCurrentChat, claimCurrentChat,
  unusableAccounts, leadPlanWindow,
  type RuntimeRow,
} from '../lib/runtimeStatus'
import { LOCAL_WARN_AT, LOCAL_WARN_RED, localContextWindow } from '../lib/localContext'
import { decodeFileRef, FILE_REF_PREFIX, looksLikeFileRef, remarkFileRefs, stripLineSuffix } from '../lib/fileRefs'
import { OpenFileContext } from '../lib/openFileContext'
import {
  Chat,
  ChatMessage,
  ChatEventResult,
  ChatToolCall,
  HistoryMessage,
  Project,
  SessionHistoryResponse,
  PrevSession,
  RichTool,
  TurnMetrics,
  ActivityEventSubagent,
  ActivityEventCompact,
  ChatEventCompact,
  ActivityEventBoard,
  AgentProviderInfo,
  Provider,
} from '../types'
import { useProjectActivity, useSeedCursor } from '../hooks/useProjectActivity'
import { useMonitors } from '../hooks/useMonitors'
import { MonitorsPanel } from '../components/MonitorsPanel'
import { parseSseLine, readSseStream } from '../hooks/useChatStream'
import { MODELS, modelLabel } from '../lib/models'
import {
  PROVIDER_IDS, canForgetTurn, continuityField, isAdapterProvider, providerLabel, providerUnavailableReason, selectableProviders,
} from '../lib/providers'
import {
  ForgetAnchor, chatForgottenAffectsMe, composerAfterForget, deletedChatSession, forgetAnchorFor, forgottenToast,
  residueMessage,
} from '../lib/forget'
import { answerText, appendNote as appendNoteWith } from '../lib/progressNotes'
import { ForgetDialog } from '../components/ForgetDialog'
import { errorTextFromBody, refusalReason } from '../lib/refusal'
import { playChime } from '../lib/chime'
import { t } from '../i18n'
import { setAppBusy } from '../lib/appBusy'
import { isLocalCliCommand } from '../localCommands'
import {
  OLDER_PAGE, OLDER_TRIGGER_PX, breakReason, breakRow, continuesAfterReset, historyId, nextOlder, olderAfterHydrate,
  sinceFor,
} from '../lib/historyPaging'
import { streamErrorText } from '../lib/streamErrors'
import { openAccountLogin, loginRequiredAccount } from '../lib/accountLogin'
import { Modal, ModalHead } from '../components/Modal'
import { Paperclip, ClipboardList, Wrench, Clock, Square, Pencil, Trash2, File, Image, Flame, Snowflake, Plus } from 'lucide-react'

// ─── Spec-035: Sub-agent lane ─────────────────────────────────────────────────

/** Live state of a single sub-agent spawned during this turn. */
interface SubagentEntry {
  task_id: string
  description: string
  last_tool_name: string | null
  /** 'running' until a notification event arrives. */
  status: 'running' | 'completed' | 'failed'
  /** spec-085 Phase 3: forwarded text blocks (live nested transcript peek), capped. */
  transcript?: string[]
  /** Latest progress line ("Running sleep 20 …"). Kept OUT of `description` on purpose. */
  activity?: string
}

/** Task kinds the CLI uses for a real agent/workflow. Anything else it reports as a task
 *  (a sub-agent's own Bash call, for instance) must not become a row in the lane. */
const AGENT_TASK_TYPES = new Set(['local_agent', 'local_workflow'])

/** Client-side cap on kept sub-agent text blocks (server already caps per-turn volume). */
const SUBAGENT_TRANSCRIPT_KEEP = 30

/** Reduce a raw subagent bus/SSE event into a SubagentEntry state update. */
function applySubagentEvent(
  prev: SubagentEntry[],
  evt: ActivityEventSubagent,
): SubagentEntry[] {
  const { task_id, subtype, description, status, last_tool_name } = evt
  const existing = prev.find(e => e.task_id === task_id)
  // The CLI reports a sub-agent's own tool executions as tasks as well, with the command as
  // their description. Rows used to be created from ANY event, so one running agent showed as
  // three (the ⚙ chip read 2/3) titled "sleep 20 && echo slept-1". A row is opened only for a
  // task the CLI typed as an agent/workflow — or, for servers too old to send task_type, for
  // an explicit 'started' (the pre-fix behaviour, minus the phantom rows).
  const isAgentTask = evt.task_type == null
    ? subtype === 'started'
    : AGENT_TASK_TYPES.has(evt.task_type)
  if (subtype === 'started') {
    if (existing || !isAgentTask) return prev  // idempotent; tool-tasks get no row
    return [...prev, {
      task_id,
      description: description ?? '',
      last_tool_name: null,
      status: 'running',
    }]
  }
  if (subtype === 'progress') {
    if (!existing) {
      if (!isAgentTask) return prev
      return [...prev, {
        task_id,
        description: description ?? '',
        last_tool_name: last_tool_name ?? null,
        status: 'running',
      }]
    }
    return prev.map(e => e.task_id !== task_id ? e : {
      ...e,
      last_tool_name: last_tool_name ?? e.last_tool_name,
      // `description` is the agent's TASK and must survive: a progress event's description is
      // the current activity ("Running sleep 20 && echo slept-2"), and writing it over the
      // title erased the agent's identity the moment it touched a tool.
      activity: description ?? e.activity,
    })
  }
  if (subtype === 'notification') {
    const terminal: SubagentEntry['status'] = status === 'completed' ? 'completed' : 'failed'
    if (!existing) {
      if (!isAgentTask) return prev
      return [...prev, {
        task_id,
        description: description ?? '',
        last_tool_name: null,
        status: terminal,
      }]
    }
    return prev.map(e => e.task_id !== task_id ? e : { ...e, status: terminal })
  }
  if (subtype === 'text' && evt.text) {
    // spec-085 Phase 3: append a forwarded text block to the agent's live transcript peek.
    if (!existing) {
      // text before started (rare ordering) — create the row so nothing is lost
      return [...prev, {
        task_id,
        description: description ?? '',
        last_tool_name: null,
        status: 'running',
        transcript: [evt.text],
      }]
    }
    return prev.map(e => e.task_id !== task_id ? e : {
      ...e,
      transcript: [...(e.transcript ?? []), evt.text!].slice(-SUBAGENT_TRANSCRIPT_KEEP),
    })
  }
  return prev
}

/** Coerce a raw bus/SSE event object into ActivityEventSubagent, handling both shapes:
 *  - {kind:"subagent", ...}  (TG consumer path)
 *  - {type:"subagent", ...}  (chat path via live buffer, no kind field)
 */
function toSubagentEvent(raw: Record<string, unknown>): ActivityEventSubagent | null {
  const isSubagent = raw['kind'] === 'subagent' || raw['type'] === 'subagent'
  if (!isSubagent) return null
  return {
    kind: 'subagent',
    run_id: (raw['run_id'] as string | null) ?? null,
    type: raw['type'] as string | undefined,
    subtype: raw['subtype'] as ActivityEventSubagent['subtype'],
    task_id: (raw['task_id'] as string) ?? '',
    description: (raw['description'] as string | null) ?? null,
    status: (raw['status'] as string | null) ?? null,
    summary: (raw['summary'] as string | null) ?? null,
    last_tool_name: (raw['last_tool_name'] as string | null) ?? null,
    text: raw['text'] as string | undefined,
    seq: raw['seq'] as number | undefined,
  }
}

interface Props {
  project: Project
  onProjectsReload: () => void
  /** When the project tab becomes visible (false→true) — check running status. */
  isActive?: boolean
  /** Desktop-split only: whether the chat pane is collapsed. Passed only from the desktop-split render site. */
  collapsed?: boolean
  /** Desktop-split only: toggle function for collapsing/expanding the chat pane. Passed only from the desktop-split render site. */
  onToggleCollapse?: () => void
  /** Desktop-split only: whether the chat pane is full-screen (left project pane hidden). */
  chatMax?: boolean
  /** Desktop-split only: toggle full-screen chat (hide/restore the project pane). */
  onToggleChatMax?: () => void
  /** Mobile only: when true, collapse the top session bar (Row3) — driven by ProjectView's scroll detection. */
  chromeCollapsed?: boolean
  /** Spec-052: called when the user clicks [Open card] in a board event row. Switches the left pane to the board tab. */
  onOpenCard?: (cardId: string) => void
  /** Spec-052 Phase 4a: a card to discuss (from the board) — binds the active-card banner + seeds the composer. */
  discussCard?: { cardId: string; title: string } | null
  /** Called after discussCard has been consumed, so the parent can clear it. */
  onDiscussConsumed?: () => void
  /** Live model registry from /api/models; undefined → use bundled static MODELS. */
  models?: { value: string; label: string }[]
  /** Changes when a chat was opened from outside (a go link): re-read the chats and the active one. */
  chatsNonce?: number
}

type ModelKey = 'fable' | 'opus' | 'sonnet' | 'haiku'
// Effort ladder — the value IS the effort string sent to the engine (as think_mode).
type ThinkMode = 'low' | 'medium' | 'high' | 'xhigh' | 'max' | 'ultra'

const THINK_MODE_VALUES: ThinkMode[] = ['low', 'medium', 'high', 'xhigh', 'max', 'ultra']
const DEFAULT_THINK_MODE: ThinkMode = 'xhigh'

// Official SDK effort names verbatim — no renaming (matches Claude CLI / API effort levels).
const THINK_MODES: { value: ThinkMode; label: string }[] = [
  { value: 'low',    label: 'low'    },
  { value: 'medium', label: 'medium' },
  { value: 'high',   label: 'high'   },
  { value: 'xhigh',  label: 'xhigh'  },
  { value: 'max',    label: 'max'    },
  { value: 'ultra',  label: 'ultra · automatic delegation' },
]

/** Coerce any stored value (incl. legacy 'min'/'default'/'max'-as-H) to a valid ladder value. */
function coerceThinkMode(stored: string | null): ThinkMode {
  return (stored && (THINK_MODE_VALUES as string[]).includes(stored))
    ? (stored as ThinkMode)
    : DEFAULT_THINK_MODE
}

function thinkModeStorageKey(projectId: string, chatId?: string) {
  // Spec-037: per-chat storage key; falls back to per-project for callers without a chat yet
  return chatId ? `cops.chat.thinkmode.${projectId}:${chatId}` : `cops.chat.thinkmode.${projectId}`
}

function ultracodeStorageKey(projectId: string, chatId?: string) {
  // spec-058: per-chat ultracode toggle; falls back to per-project for callers without a chat yet.
  return chatId ? `cops.chat.ultracode.${projectId}:${chatId}` : `cops.chat.ultracode.${projectId}`
}

function autoRotateStorageKey(projectId: string, chatId?: string) {
  // T3: per-chat auto-rotate toggle; mirrors ultracodeStorageKey pattern.
  return chatId ? `cops.chat.autorotate.${projectId}:${chatId}` : `cops.chat.autorotate.${projectId}`
}

function planModeStorageKey(projectId: string, chatId?: string) {
  // spec-080: per-chat plan-mode toggle; mirrors ultracodeStorageKey pattern.
  return chatId ? `cops.chat.planmode.${projectId}:${chatId}` : `cops.chat.planmode.${projectId}`
}

function askModeStorageKey(projectId: string, chatId?: string) {
  // spec-082 A: per-chat ask-mode toggle; mirrors planModeStorageKey pattern.
  return chatId ? `cops.chat.askmode.${projectId}:${chatId}` : `cops.chat.askmode.${projectId}`
}

function draftStorageKey(projectId: string, chatId?: string) {
  // Per-chat draft key; falls back to per-project when chatId is not yet known.
  return chatId ? `cops.chat.draft.${projectId}:${chatId}` : `cops.chat.draft.${projectId}`
}

function goalStorageKey(projectId: string, chatId?: string) {
  // spec-089 §5: per-chat 🎯 goal chip. Client-side approximation on purpose: the CLI DOES
  // write a durable, server-readable record (a `type:"attachment"` message with
  // `attachment.type==="goal_status"` appended to the session transcript, and read back via
  // the same mechanism the CLI itself uses to restore an active goal on session resume — see
  // the bundled CLI's `Zfr`/`WJt`/`iAe`/`sAe` — spec-076's server-side overlay was removed
  // 2026-07-22, and no such attachment existed in the transcripts probed 2026-09-01, only
  // because `/goal` had not actually been used in that window, not because the mechanism is
  // unreachable), but wiring a transcript scan (locate the right session's JSONL, walk
  // messages for the latest unresolved goal_status attachment, mirror the CLI's own
  // met/failed semantics) is real new surface — left as a follow-up. This localStorage
  // record is the client's own memory of the operator's last `/goal <text>` send, nothing
  // more. Mirrors ultracodeStorageKey's per-chat/per-project fallback pattern.
  return chatId ? `cops.chat.goal.${projectId}:${chatId}` : `cops.chat.goal.${projectId}`
}

// spec-089 §5: the bundled CLI treats all of these as "clear the goal" (see the `/goal`
// command's own `k = new Set([...])` / `oAe()` check) — not just the literal word "clear".
// Matching it exactly here keeps the chip in sync with what the CLI itself will do.
const GOAL_CLEAR_WORDS = new Set(['clear', 'stop', 'off', 'reset', 'none', 'cancel'])

/** spec-089 §5: classify a `/goal ...` send for the goal-chip side effect. Bare "/goal" with
 * no argument is a CLI query (shows the current goal) — no side effect, returns null. */
function parseGoalCommand(raw: string): { kind: 'set'; text: string } | { kind: 'clear' } | null {
  const m = /^\/goal(?:\s+([\s\S]*))?$/i.exec(raw.trim())
  if (!m) return null
  const rest = (m[1] ?? '').trim()
  if (!rest) return null
  return GOAL_CLEAR_WORDS.has(rest.toLowerCase()) ? { kind: 'clear' } : { kind: 'set', text: rest }
}

/** Rough token estimate: ~4 characters per token (common heuristic for English/Russian). */
function estimateTokens(messages: ChatMessage[]): number {
  let total = 0
  for (const m of messages) {
    total += m.text.length
    for (const t of m.tools) {
      total += JSON.stringify(t).length
    }
  }
  return Math.round(total / 4)
}

function formatTokens(n: number): string {
  if (n < 1000) return `${n}`
  if (n < 10000) return `${(n / 1000).toFixed(1)}K`
  return `${Math.round(n / 1000)}K`
}

/**
 * Formats a context-window maximum as a short denominator: 1_000_000 → "1M",
 * 2_000_000 → "2M", 200_000 → "200K". Used for the "used / max" context label
 * so the window reads "196K / 1M" rather than "196K / 1000K".
 */
function formatMax(n: number): string {
  if (n >= 1_000_000) {
    const m = n / 1_000_000
    return `${Number.isInteger(m) ? m : m.toFixed(1)}M`
  }
  return formatTokens(n)
}

/** Formats duration: 0:05, 1:23, 12:45. */
function formatDuration(sec: number): string {
  const s = Math.max(0, Math.floor(sec))
  const m = Math.floor(s / 60)
  const r = s % 60
  return `${m}:${r.toString().padStart(2, '0')}`
}

// ─── Spec-022 / Spec-033: Cost visibility constants ───────────────────────────
// Anthropic default ephemeral prompt-cache TTL = 5 min (not 60; 1-hour TTL is
// opt-in via cache_control.ttl:"1h" and this app does NOT set it).
const CACHE_TTL_MS = 5 * 60 * 1000  // Anthropic default ephemeral prompt-cache TTL = 5 min
const CACHE_WARM_PCT = 70   // ≥70% cache-hit → warm (♨️)
const CACHE_COLD_PCT = 30   // <30% cache-hit → cold (🧊)

/** Format HH:MM from a Date or ms timestamp. */
function fmtHHMM(ts: number): string {
  const d = new Date(ts)
  const h = d.getHours().toString().padStart(2, '0')
  const m = d.getMinutes().toString().padStart(2, '0')
  return `${h}:${m}`
}

/** Compact per-message stamp shown next to the copy/save actions.
 *  Today → "HH:MM" (date is implicit); earlier this year → "Sep 1 HH:MM" in the browser's
 *  locale ("1 сент. HH:MM"); earlier year → "Sep 1, 2025 HH:MM". The old "DD.MM" form did
 *  not read as a date at a glance (spec-088). Full locale date/time is on the hover title. */
function fmtStamp(ts: number): string {
  const now = new Date()
  const today = now.toDateString()
  if (today !== _stampDay) { _stampDay = today; _stampCache.clear() }
  const hit = _stampCache.get(ts)
  if (hit !== undefined) return hit
  const d = new Date(ts)
  const hhmm = fmtHHMM(ts)
  let out = hhmm
  if (!sameLocalDay(ts, now.getTime())) {
    const opts: Intl.DateTimeFormatOptions = { day: 'numeric', month: 'short' }
    if (d.getFullYear() !== now.getFullYear()) opts.year = 'numeric'
    out = `${d.toLocaleDateString(undefined, opts)} ${hhmm}`
  }
  _stampCache.set(ts, out)
  return out
}

// Stamps are formatted on EVERY render of the feed (each composer keystroke, each streamed delta),
// and toLocale*String builds a new Intl formatter per call: on a scrolled-back feed of 520
// messages that was 63 % of the time a keystroke took. A message's time never changes, so both
// strings are cached; fmtStamp's cache is dropped when the day rolls over ("today" changes).
let _stampDay = ''
const _stampCache = new Map<number, string>()
const _fullStampCache = new Map<number, string>()

/** `new Date(ts).toLocaleString()`, cached (the hover title of a message's time). */
function fmtFullStamp(ts: number): string {
  let out = _fullStampCache.get(ts)
  if (out === undefined) {
    out = new Date(ts).toLocaleString()
    _fullStampCache.set(ts, out)
  }
  return out
}

function sameLocalDay(a: number, b: number): boolean {
  const x = new Date(a), y = new Date(b)
  return x.getFullYear() === y.getFullYear() && x.getMonth() === y.getMonth() && x.getDate() === y.getDate()
}

/** Full localized date for a day separator ("Tuesday, September 1" / "вторник, 1 сентября"),
 *  with the year once it differs from the current one. Browser locale on purpose. */
function fmtDayLabel(ts: number): string {
  const d = new Date(ts)
  const opts: Intl.DateTimeFormatOptions = { weekday: 'long', day: 'numeric', month: 'long' }
  if (d.getFullYear() !== new Date().getFullYear()) opts.year = 'numeric'
  return d.toLocaleDateString(undefined, opts)
}

/** spec-088: the day-separator label to render ABOVE message `idx` (start timestamp `ts`), or
 *  null when the nearest earlier timestamped message is on the same calendar day. The first
 *  timestamped message always gets one, so a transcript opened after weeks away says when it
 *  starts and when it last moved. */
function daySepLabel(messages: ChatMessage[], idx: number, ts: number | undefined): string | null {
  if (ts == null) return null
  for (let j = idx - 1; j >= 0; j--) {
    const p = messages[j].ts
    if (p != null) return sameLocalDay(p, ts) ? null : fmtDayLabel(ts)
  }
  return fmtDayLabel(ts)
}

/** Format a turn duration from milliseconds. E.g. "38s", "2m 41s". Returns null when ms is null. */
function fmtTurnDuration(ms: number | null | undefined): string | null {
  if (ms == null) return null
  const s = Math.round(ms / 1000)
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  const r = s % 60
  return r > 0 ? `${m}m ${r}s` : `${m}m`
}

/** Format MM:SS countdown from total seconds remaining. */
function fmtCountdown(totalSec: number): string {
  const s = Math.max(0, Math.floor(totalSec))
  const m = Math.floor(s / 60)
  const r = s % 60
  return `${m.toString().padStart(2, '0')}:${r.toString().padStart(2, '0')}`
}

/** Format a gap (ms) as human-readable: "2m", "1h 5m", "3h". */
function fmtGap(ms: number): string {
  const totalMin = Math.round(ms / 60000)
  if (totalMin < 60) return `${totalMin}m`
  const h = Math.floor(totalMin / 60)
  const m = totalMin % 60
  return m > 0 ? `${h}h ${m}m` : `${h}h`
}

/** Short hint for tool — what is currently running. */
function toolHint(tool: RichTool): string {
  if (tool.kind === 'bash') {
    const cmd = tool.cmd.trim().split('\n')[0]
    return cmd.length > 50 ? cmd.slice(0, 50) + '…' : cmd
  }
  if (tool.kind === 'edit' || tool.kind === 'write' || tool.kind === 'read') {
    const fname = tool.file.split('/').pop() || tool.file
    return fname
  }
  if (tool.kind === 'search') {
    return tool.pattern.length > 40 ? tool.pattern.slice(0, 40) + '…' : tool.pattern
  }
  return ''
}

/**
 * Collapses a run of >1 consecutive tool calls (one bubble's `tools` array) into a
 * single toggle row — collapsed by default. A single tool call never goes through
 * this component (the caller renders it as a plain ToolBlock instead).
 * While the turn is still streaming, `liveTool` is the most recently appended call —
 * shown inline in the header so live feedback survives the collapse; once the turn
 * ends the header falls back to the plain count and stays collapsed.
 */
function ToolGroup({ tools, expanded, onToggle, liveTool }: {
  tools: ChatToolCall[]
  expanded: boolean
  onToggle: () => void
  liveTool: RichTool | null
}) {
  let liveLabel = ''
  if (liveTool) {
    const hint = toolHint(liveTool)
    liveLabel = hint ? `${liveTool.name} · ${hint}` : liveTool.name
  }
  return (
    <div className="chat-tools-group">
      <button
        type="button"
        className="chat-tools-group-toggle"
        onClick={onToggle}
        aria-expanded={expanded}
      >
        <span className="chat-tools-group-caret" aria-hidden="true">›</span>
        <Wrench size={12} className="chat-tool-lucide" />
        <span>{t['chat.tools_group'].replace('{n}', String(tools.length))}</span>
        {liveLabel && <span className="chat-tools-group-live">· ↳ {liveLabel}</span>}
      </button>
      {expanded && (
        <div className="chat-tools">
          {tools.map((tool, i) => <ToolBlock key={i} tool={tool} />)}
        </div>
      )}
    </div>
  )
}

interface RunIndicator {
  startedAt: number
  lastEventAt: number
  currentTool: RichTool | null
  source: 'chat' | 'card' | 'bg'
}

interface Attachment {
  id: string
  name: string
  path?: string
  /** Servable HTTP URL for inline image/video preview (set on upload success). */
  url?: string
  uploading: boolean
  error?: string
}

// spec-071 stall watchdog: the backend pings the chat stream every ~20s, so this much silence
// means the socket is dead (tunnel drop the browser never noticed — reader.read() would pend
// forever and the canvas froze until the next send exposed it). Abort + recover instead.
const CHAT_STREAM_STALL_MS = 75_000

// Stream response segmentation: at the text↔tool boundary a NEW assistant message is opened.
type StreamChunk =
  | { kind: 'text'; text: string }
  | { kind: 'tool'; tool: ChatToolCall }

function appendChunk(messages: ChatMessage[], chunk: StreamChunk): ChatMessage[] {
  const last = messages[messages.length - 1]
  const lastIsAsstStreaming = !!(last && last.role === 'assistant' && last.streaming)

  if (chunk.kind === 'text') {
    if (lastIsAsstStreaming && last!.tools.length === 0) {
      return [...messages.slice(0, -1), { ...last!, text: last!.text + chunk.text }]
    }
    const closed = lastIsAsstStreaming
      ? [...messages.slice(0, -1), { ...last!, streaming: false }]
      : messages
    return [...closed, { id: nextId(), role: 'assistant', text: chunk.text, tools: [], streaming: true }]
  }

  // tool
  if (lastIsAsstStreaming && last!.text === '') {
    return [...messages.slice(0, -1), { ...last!, tools: [...last!.tools, chunk.tool] }]
  }
  const closed = lastIsAsstStreaming
    ? [...messages.slice(0, -1), { ...last!, streaming: false }]
    : messages
  return [...closed, { id: nextId(), role: 'assistant', text: '', tools: [chunk.tool], streaming: true }]
}

/**
 * Spec-029 §1: Append an incremental text delta to the in-progress assistant bubble.
 * Creates a new streaming assistant message if none is open yet.
 * Behaviour mirrors appendChunk for the `text` kind — deltas always go to a text-only bubble.
 */
function appendDelta(messages: ChatMessage[], delta: string): ChatMessage[] {
  const last = messages[messages.length - 1]
  const lastIsAsstStreaming = !!(last && last.role === 'assistant' && last.streaming)
  if (lastIsAsstStreaming && last!.tools.length === 0) {
    // Append delta to existing streaming text bubble
    return [...messages.slice(0, -1), { ...last!, text: last!.text + delta }]
  }
  if (lastIsAsstStreaming) {
    // Close the current tool-containing bubble and start a fresh text bubble
    return [
      ...messages.slice(0, -1),
      { ...last!, streaming: false },
      { id: nextId(), role: 'assistant', text: delta, tools: [], streaming: true },
    ]
  }
  // No open streaming bubble — create one
  return [...messages, { id: nextId(), role: 'assistant', text: delta, tools: [], streaming: true }]
}

/**
 * Spec-029 §1: Reconcile finalized text block with any accumulated delta text.
 * When the finalized {type:"text"} block arrives after deltas, the canonical text
 * replaces whatever was accumulated (ensuring exact match, no double-render).
 * Falls back to appendChunk if the last message is not a pure streaming text bubble
 * (e.g. no deltas arrived — first {type:"text"} in a non-delta session).
 */
function reconcileFinalText(messages: ChatMessage[], finalText: string): ChatMessage[] {
  const last = messages[messages.length - 1]
  if (last && last.role === 'assistant' && last.streaming && last.tools.length === 0) {
    // Replace accumulated delta text with the canonical final text — no double-render.
    // (Tool calls split each text block into its own bubble — see the bus dispatch fix — so
    // `last` only ever holds THIS block's deltas here; the replace is an exact no-op.)
    return [...messages.slice(0, -1), { ...last!, text: finalText }]
  }
  // No open text bubble (deltas never arrived, or last bubble has tools) — use normal append
  return appendChunk(messages, { kind: 'text', text: finalText })
}

// Progress notes (lib/progressNotes): sealed fragments, never merged into an open bubble.
function appendNote(messages: ChatMessage[], text: string): ChatMessage[] {
  return appendNoteWith(messages, text, nextId)
}

function finalizeStreaming(messages: ChatMessage[], err?: string): ChatMessage[] {
  const last = messages[messages.length - 1]
  if (last && last.role === 'assistant' && last.streaming) {
    const updated: ChatMessage = { ...last, streaming: false }
    if (err) updated.error = err
    return [...messages.slice(0, -1), updated]
  }
  return messages
}

/** Finalize streaming and attach per-turn metrics from the result event. */
function finalizeStreamingWithMetrics(
  messages: ChatMessage[],
  resultEvt: ChatEventResult,
  nowMs: number,
): ChatMessage[] {
  const last = messages[messages.length - 1]
  if (last && last.role === 'assistant' && last.streaming) {
    const metrics: TurnMetrics | undefined =
      resultEvt.cache_hit_pct != null && resultEvt.prompt_tokens != null
        ? {
            cache_hit_pct: resultEvt.cache_hit_pct ?? 0,
            prompt_tokens: resultEvt.prompt_tokens ?? 0,
            cache_read_tokens: resultEvt.cache_read_tokens ?? 0,
            fresh_tokens: resultEvt.fresh_tokens ?? 0,
            duration_ms: resultEvt.duration_ms ?? null,
            utilization: resultEvt.utilization ?? null,
          }
        : undefined
    const updated: ChatMessage = { ...last, streaming: false, ts: nowMs, metrics }
    return [...messages.slice(0, -1), updated]
  }
  return messages
}

/**
 * A live run with no bus event for this long means the stream is gone, not that the agent is
 * quiet — the watchdog in useProjectActivity gives up after 40 s, so this backstop sits past
 * that. A long tool call is genuinely silent, so the repair must stay cheap and idempotent:
 * it replays the /live buffer onto session history, exactly what a reload does.
 */
const BUS_SILENCE_REPAIR_MS = 60_000

/**
 * Direct-POST-stream fallback renderer threshold. The bus is the sole render source
 * (spec-063 Stage 2a) — but the SAME tab that is actively POSTing /chat right now has a
 * second, independent connection carrying the identical content (webapp.py's api_project_chat
 * writes every text_delta/text/tool frame to BOTH the bus and this response body, back to
 * back, from the same coroutine — see the seq comment on those _send() calls). If a real
 * content frame arrives here while the bus has been silent this long, that is hard local
 * evidence the bus connection is dead for THIS turn (not just quiet — a quiet tool call would
 * make BOTH channels silent together), so render from here instead of leaving the canvas
 * blank until the bus reconnects or the turn ends. Short relative to BUS_SILENCE_REPAIR_MS /
 * the bus hook's own 40s dead-socket detector, because this signal is much stronger: it is
 * corroborated by bytes arriving on a sibling connection at this exact instant. Frames carry
 * the same seq as their bus twin, so lastAppliedSeqRef dedups the bus's later replay of the
 * identical event once it recovers — no double-render either way.
 */
const DIRECT_STREAM_FALLBACK_MS = 8_000

let _msgCounter = 0
function nextId() { return `msg-${++_msgCounter}` }

function makeUserMsg(text: string): ChatMessage {
  return { id: nextId(), role: 'user', text, tools: [], streaming: false, ts: Date.now() }
}

function makeAssistantMsg(): ChatMessage {
  return { id: nextId(), role: 'assistant', text: '', tools: [], streaming: true }
}

// spec-052 Phase 7: shared board-strip helpers (live handler + hydration use both).
function boardEventKey(b: ActivityEventBoard): string {
  return `${b.card_id}:${b.event}:${b.ts}`
}
function boardEventToMsg(b: ActivityEventBoard): ChatMessage {
  return { id: nextId(), role: 'board', text: '', tools: [], streaming: false, ts: b.ts * 1000, board: b }
}

// ─── Spec-038: inline image/video renderer + full-screen lightbox ────────────

/** Returns true if the URL points to a video file (by extension). */
/** Custom img renderer for ReactMarkdown: detects video by extension and renders
 *  either a thumbnail <img> or a <video> preview; click opens the Lightbox. */
function ChatImage({ src, alt }: React.ImgHTMLAttributes<HTMLImageElement>) {
  const [open, setOpen] = useState(false)
  if (!src) return null
  const isVideo = isVideoSrc(src)
  return (
    <>
      {isVideo ? (
        <video
          className="chat-msg-video"
          src={src}
          controls
          preload="metadata"
          onClick={() => setOpen(true)}
        />
      ) : (
        <img
          className="chat-msg-img"
          src={src}
          alt={alt ?? ''}
          loading="lazy"
          onClick={() => setOpen(true)}
        />
      )}
      {open && (
        <Lightbox src={src} alt={alt ?? ''} video={isVideo} onClose={() => setOpen(false)} />
      )}
    </>
  )
}

/** Inline `code` that names a file becomes a link into the Files tab; everything else is the
 *  shared renderer untouched (mermaid, fenced blocks, plain inline code). */
function ChatCode(props: React.HTMLAttributes<HTMLElement> & { node?: unknown }) {
  const open = useContext(OpenFileContext)
  const { className, children } = props
  const text = typeof children === 'string' ? children
    : Array.isArray(children) && children.length === 1 && typeof children[0] === 'string' ? children[0] : null
  if (open && !className && text !== null && !text.includes('\n') && looksLikeFileRef(text)) {
    const path = stripLineSuffix(text.trim())
    return (
      <code
        className="chat-file-ref"
        role="link"
        tabIndex={0}
        title={`Open ${path} in Files`}
        // stopPropagation/preventDefault: `[`x.md`](https://…)` nests this in a link, and one click
        // must open the file, not also navigate away.
        onClick={e => { e.preventDefault(); e.stopPropagation(); open(path) }}
        onKeyDown={e => { if (e.key === 'Enter') open(path) }}
      >
        {children}
      </code>
    )
  }
  const Base = mdComponents.code as React.ElementType
  return <Base {...props} />
}

/** `a`: links the remarkFileRefs plugin made from loose paths open the Files tab; all other links
 *  behave exactly as before. */
function ChatLink({ href, children, node: _node, ...rest }: React.AnchorHTMLAttributes<HTMLAnchorElement> & { node?: unknown }) {
  const open = useContext(OpenFileContext)
  if (href && href.startsWith(FILE_REF_PREFIX)) {
    const path = decodeFileRef(href)
    if (!open || !path) return <>{children}</>  // no Files tab here, or a malformed reference: plain text
    return (
      <a
        href="#"
        className="chat-file-ref"
        title={`Open ${path} in Files`}
        onClick={e => { e.preventDefault(); open(path) }}
      >
        {children}
      </a>
    )
  }
  return <a href={href} {...rest}>{children}</a>
}

const _mdComponents = { ...mdComponents, img: ChatImage, code: ChatCode, a: ChatLink }
const _chatRemarkPlugins = [remarkGfm, remarkFileRefs]

// One message body, memoised on its text. The feed re-renders on every composer keystroke and
// every streamed delta; re-parsing every unchanged body each time froze typing once a long session
// was scrolled back (520 messages: ~160 ms per key, measured in the scroll-back e2e).
const ChatMarkdown = memo(function ChatMarkdown({ text }: { text: string }) {
  return <ReactMarkdown remarkPlugins={_chatRemarkPlugins} components={_mdComponents}>{text}</ReactMarkdown>
})

// Where scrolling back crosses a context reset: the session above ended here, the one below began
// with a fresh context — carrying a handoff summary, or nothing.
const SessionBreakRow = memo(function SessionBreakRow({ prev }: { prev: PrevSession }) {
  const [open, setOpen] = useState(false)
  const when = prev.at != null ? fmtStamp(Math.round(prev.at * 1000)) : null
  return (
    <div className="chat-session-break" data-prev-session={prev.session_id}>
      <div className="chat-day-sep chat-session-break-line">
        <span>New session{when ? ` · ${when}` : ''}</span>
      </div>
      <div className="chat-session-break-body">
        <span>
          {breakReason(prev)} · {prev.carried ? 'context reset, handoff summary carried over' : 'context reset, nothing carried over'}
          {!prev.available && ' · the earlier transcript is unavailable'}
        </span>
        {prev.handoff && (
          <button className="chat-board-event-btn" onClick={() => setOpen(o => !o)} aria-expanded={open}>
            {open ? 'Hide handoff' : 'Show handoff'}
          </button>
        )}
      </div>
      {open && prev.handoff && (
        <div className="chat-session-break-handoff"><ChatMarkdown text={prev.handoff} /></div>
      )}
    </div>
  )
})

// A native compaction (the CLI's auto-compact or a /compact): the SAME session goes on from a
// summary the model wrote. The transcript stores that summary as a user line, so without this row
// it read as a 13K-character message from the operator. Shaped like a session break on purpose —
// the summary is what the agent now remembers, so it stays one click away.
const CompactRow = memo(function CompactRow({ summary, ts }: { summary: string; ts?: number }) {
  const [open, setOpen] = useState(false)
  const when = ts != null ? fmtStamp(ts) : null
  return (
    <div className="chat-session-break chat-compact-row">
      <div className="chat-day-sep chat-session-break-line">
        <span>Context compacted{when ? ` · ${when}` : ''}</span>
      </div>
      <div className="chat-session-break-body">
        <span>same session · earlier messages replaced by the model's summary</span>
        {summary && (
          <button className="chat-board-event-btn" onClick={() => setOpen(o => !o)} aria-expanded={open}>
            {open ? 'Hide summary' : 'Show summary'}
          </button>
        )}
      </div>
      {open && summary && (
        <div className="chat-session-break-handoff"><ChatMarkdown text={summary} /></div>
      )}
    </div>
  )
})

// ─── Message-action icons (small, icon-only — Gemini/Perplexity style) ─────────
const IconCopy = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
  </svg>
)
const IconForget = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M3 6h18" /><path d="M8 6V4h8v2" /><path d="M19 6l-1 14H6L5 6" /><path d="M10 11v6M14 11v6" />
  </svg>
)

const IconCheck = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M20 6 9 17l-5-5" />
  </svg>
)
const IconBoardPlus = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <rect x="3" y="3" width="18" height="18" rx="2" />
    <path d="M12 8v8M8 12h8" />
  </svg>
)

// ─── MsgCopyButton ────────────────────────────────────────────────────────────
// Copies the full markdown text of a completed assistant message to the clipboard.
// Visible on hover of the parent .chat-msg container (CSS-driven opacity).

function MsgCopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false)
  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch { /* clipboard blocked */ }
  }
  return (
    <button
      className={`msg-act-btn${copied ? ' msg-act-btn--ok' : ''}`}
      onClick={handleCopy}
      title={copied ? 'Copied' : 'Copy message'}
      aria-label="Copy message"
    >
      {copied ? <IconCheck /> : <IconCopy />}
    </button>
  )
}

// ─── RewindButton (spec-073) ─────────────────────────────────────────────────
// File undo: restores tracked files to their state BEFORE this user message ran
// (SDK file checkpointing). Chat history is untouched. Requires a live session
// client — the backend answers 409 with a human explanation otherwise.
function RewindButton({ projectId, messageUuid }: { projectId: string; messageUuid: string }) {
  const [state, setState] = useState<'idle' | 'busy' | 'ok' | 'err'>('idle')
  const [errText, setErrText] = useState('')
  const handleRewind = async () => {
    if (state === 'busy') return
    if (!window.confirm(t['chat.rewind_confirm'])) return
    setState('busy')
    try {
      await api.rewindFiles(projectId, messageUuid)
      setState('ok')
      setTimeout(() => setState('idle'), 2500)
    } catch (e) {
      setErrText(e instanceof Error ? e.message : String(e))
      setState('err')
      setTimeout(() => setState('idle'), 5000)
    }
  }
  return (
    <button
      className={`msg-act-btn${state === 'ok' ? ' msg-act-btn--ok' : ''}`}
      onClick={handleRewind}
      title={state === 'err' ? errText : state === 'ok' ? t['chat.rewind_done'] : t['chat.rewind_title']}
      aria-label={t['chat.rewind_title']}
    >
      {state === 'ok' ? <IconCheck /> : state === 'err' ? '⚠' : '⏪'}
    </button>
  )
}

// ─── SaveToBoardButton (spec-052 Phase 4b) ───────────────────────────────────
// Saves the current text selection (or the whole message) as a Backlog card.
// The board emits its own board_event on create, which surfaces back in the chat.
function SaveToBoardButton({ projectId, text }: { projectId: string; text: string }) {
  const [saved, setSaved] = useState(false)
  const handleSave = async () => {
    let title = ''
    try {
      const sel = window.getSelection()?.toString().trim()
      if (sel) title = sel
    } catch { /* selection unavailable */ }
    if (!title) title = text.trim()
    title = title.replace(/\s+/g, ' ').slice(0, 200)
    if (!title) return
    try {
      await api.createTask(projectId, title, 'backlog')
      setSaved(true)
      setTimeout(() => setSaved(false), 1500)
    } catch { /* create failed — board unchanged */ }
  }
  return (
    <button
      className={`msg-act-btn msg-act-btn--labeled${saved ? ' msg-act-btn--ok' : ''}`}
      onClick={handleSave}
      title="Save selection (or this message) to the board"
      aria-label="Save to board"
    >
      {saved ? <IconCheck /> : <IconBoardPlus />}
      <span className="msg-act-btn__label">{saved ? 'Saved' : 'Save to board'}</span>
    </button>
  )
}

// ─── CacheCountdownBadge ─────────────────────────────────────────────────────
// Isolated ticker so the parent ChatTab does NOT re-render on each second tick.
// Restored from commit 6e286cb (flicker-safe memo pattern).

interface CacheCountdownBadgeProps {
  lastTurnEndMs: number | null
  lastCacheHitPct: number | null
  /** Last assistant turn metrics (derived from messages in parent, passed down to avoid re-computing). */
  lastAssistantMetrics: TurnMetrics | undefined
  /** Whether a run is currently active. */
  isRunning: boolean
}

const CacheCountdownBadge = memo(function CacheCountdownBadge({
  lastTurnEndMs,
  lastCacheHitPct,
  lastAssistantMetrics,
  isRunning,
}: CacheCountdownBadgeProps) {
  // Own tick state — only this small component re-renders every second.
  const [, setCacheTick] = useState<number>(Date.now())

  useEffect(() => {
    if (lastTurnEndMs === null) return
    const remaining = CACHE_TTL_MS - (Date.now() - lastTurnEndMs)
    if (remaining <= 0) return
    const id = setInterval(() => setCacheTick(Date.now()), 1000)
    return () => clearInterval(id)
  }, [lastTurnEndMs])

  let isWarm = false
  let remainingSec = 0
  if (isRunning) {
    isWarm = true
  } else if (lastTurnEndMs !== null) {
    remainingSec = Math.max(0, (CACHE_TTL_MS - (Date.now() - lastTurnEndMs)) / 1000)
    isWarm = remainingSec > 0
  }

  const effectiveCacheHitPct = lastAssistantMetrics?.cache_hit_pct ?? lastCacheHitPct
  if (!isRunning && effectiveCacheHitPct != null && effectiveCacheHitPct < CACHE_COLD_PCT) {
    isWarm = false
  }

  const cacheLabel = isRunning
    ? '♨️ running'
    : isWarm
      ? `♨️ ${fmtCountdown(remainingSec)}`
      : '⚪ cold'
  const cacheTip = isRunning
    ? 'Cache warm — agent is actively running and re-warming the prefix.'
    : isWarm
      ? `Cache warm — estimated ${fmtCountdown(remainingSec)} remaining in the 5-min window since last turn end. Actual warm/cold is confirmed by the measured cache-hit % of the last turn.`
      : 'Cache cold — next turn will re-read the full prompt at full price.'

  return (
    <span style={{
      color: isWarm ? 'var(--green)' : 'var(--text2)',
      cursor: 'default',
      fontSize: 11,
      whiteSpace: 'nowrap',
    }} title={cacheTip}>
      {cacheLabel}
    </span>
  )
})

// ─── ModelThinkButton ────────────────────────────────────────────────────────
// Combined pill: "<Model> · <H|M|L>" that opens ONE popover to pick both the model
// and the thinking level. Used on BOTH mobile (composer bar, menu opens up) and
// desktop (top bar, menu opens down via menuPlacement="down").
const THINK_TAG: Record<ThinkMode, string> = { low: 'low', medium: 'medium', high: 'high', xhigh: 'xhigh', max: 'max', ultra: 'ultra' }

type RuntimePatch = Pick<Parameters<typeof api.patchChat>[2], 'provider' | 'model' | 'account' | 'codex_account' | 'backend'>

/** spec-092: one selectable runtime = provider x account, flattened for a single-column menu.
 *  `key` is the identity the active-row check compares against, NOT a display string. */
interface RuntimeChoice {
  key: string
  label: string
  provider: Provider
  /** An explicit account id for Claude rows. Codex keeps its own pin on the row.
   *  Never null-as-"inherit": a pick from this menu is a pin, so the highlighted row and the
   *  subscription that actually answers can never disagree. */
  account: string | null
  /** spec-092 P3: "" = the provider's own cloud endpoint, "ollama" = the local box. */
  backend: string
  available: boolean
  /** Why it cannot be picked — shown as the row's tooltip. */
  reason?: string
  /** Default model for this provider, sent alongside a provider change so the resulting
   *  state validates server-side (a Codex chat pinned to a Claude alias is rejected). */
  defaultModel?: string
  /** spec-093: the store row behind this choice (tag, percentages) — absent on the
   *  synthetic "follow default" choice. */
  row?: RuntimeRow
}

const ModelThinkButton = memo(function ModelThinkButton({
  model, thinkValue, disabled, onModelChange, onThinkChange, menuPlacement = 'up', models,
  ultracode, onUltracodeChange, planMode, onPlanModeChange, planLocked,
  askMode, onAskModeChange, provider = 'claude', reasoningLevels,
  capabilities, runtimeTag, runtimeLabel,
}: {
  model: string
  thinkValue: ThinkMode
  disabled: boolean
  onModelChange: (m: string) => void
  onThinkChange: (mode: ThinkMode) => void
  menuPlacement?: 'up' | 'down'
  /** Live model registry; falls back to the bundled static MODELS when absent. */
  models?: { value: string; label: string }[]
  /** spec-058: Ultracode mode — xhigh effort + sub-agent fan-out. Per-chat toggle. */
  ultracode: boolean
  onUltracodeChange: (v: boolean) => void
  /** spec-080: Plan mode — read-only planning turn gated by an approval card. */
  planMode: boolean
  onPlanModeChange: (v: boolean) => void
  /** True while a plan is awaiting a decision — flipping the toggle then has no effect. */
  planLocked?: boolean
  /** spec-082 A: Ask mode — every non-read-only tool call waits for an Allow/Deny card. */
  askMode: boolean
  onAskModeChange: (v: boolean) => void
  provider?: Provider
  reasoningLevels?: ThinkMode[]
  /** The CURRENT runtime's capability map from the live registry. Drives the per-turn
   *  toggles: hardcoding "codex has no ask_mode" would silently let the next provider
   *  without an approval hook show an ON toggle that enforces nothing. Absent = assume
   *  capable (fail-soft on a failed DISPLAY fetch, same rule as the model list). */
  capabilities?: Record<string, boolean>
  /** spec-093: tag of the runtime this chat runs on, shown on the desktop pill. The runtime
   *  itself is chosen ONLY in the usage pill — this menu is model, thinking and modes. */
  runtimeTag?: string
  runtimeLabel?: string
}) {
  // Prefer the live registry; fall back to the bundled static list (offline / fetch failure).
  const modelList = (models && models.length > 0) ? models : MODELS
  // spec-092: capability-driven, not provider-name-driven.
  const askModeSupported = capabilities ? !!capabilities.ask_mode : true
  // Same rule for the other two per-turn options a provider may lack: Grok ships without plan
  // mode (a read-only sandbox is not deliverable there), and the server refuses a plan turn on a
  // runtime that cannot honour it. The row says so up front instead of failing at send.
  const planModeSupported = capabilities ? !!capabilities.plan_mode : true
  const multiAgentSupported = capabilities ? !!capabilities.multi_agent : true
  const adapter = isAdapterProvider(provider)
  const providerName = providerLabel(provider)
  // The row's hover text and the note under the menu say the same thing. The Claude ultracode
  // paragraph ("the agent authors multi-agent Workflows ...") is false for an adapter.
  const adapterMultiAgentHint = `Native ${providerName} subagents may split independent work and report lifecycle events here.`
  // An adapter whose registry model lists no reasoning levels has no thinking control at all:
  // drop the section (and the effort suffix on the pill) rather than show a Claude ladder that
  // maps to nothing. Registry not loaded yet (undefined) stays fail-soft, as before.
  const hasThinkControl = !adapter || !reasoningLevels || reasoningLevels.length > 0
  // Label for the current selection: live label first, then static modelLabel().
  const currentLabel = modelList.find(m => m.value === model)?.label ?? modelLabel(model)
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  const btnRef = useRef<HTMLButtonElement>(null)
  // Desktop ("down") menu: the top-bar host has overflow-x:auto + overflow-y:hidden,
  // which clips an absolutely-positioned downward menu AND sits below .chat-feed.
  // Position it as `fixed` (anchored to the button rect) so it escapes both the
  // overflow clip and the stacking context entirely. The mobile "up" menu keeps
  // plain absolute positioning (the composer bar does not clip it).
  const [fixedPos, setFixedPos] = useState<{ top: number; right: number } | null>(null)

  useEffect(() => {
    if (!open) return
    function onOut(e: MouseEvent) {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    function onKey(e: KeyboardEvent) { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', onOut)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onOut)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  // Compute fixed coordinates for the downward (desktop) menu when it opens.
  useEffect(() => {
    if (!open || menuPlacement !== 'down') { setFixedPos(null); return }
    const r = btnRef.current?.getBoundingClientRect()
    if (r) setFixedPos({ top: r.bottom + 6, right: Math.max(0, window.innerWidth - r.right) })
  }, [open, menuPlacement])

  // spec-058: when ultracode is on the CLI pins effort to xhigh (NOT max — its own /effort help
  // says "ultracode: xhigh + dynamic workflow orchestration"). Must mirror engine.ULTRACODE_EFFORT,
  // asserted by test_ultracode_effort_label_matches_engine.
  const ULTRACODE_EFFORT = 'xhigh'
  const tag = ultracode ? ULTRACODE_EFFORT : hasThinkControl ? THINK_TAG[thinkValue] : ''
  const isDown = menuPlacement === 'down'
  return (
    <div className="composer-modelthink" ref={ref}>
      <button
        ref={btnRef}
        className={`composer-modelthink-btn${ultracode ? ' ultracode-on' : ''}`}
        disabled={disabled}
        aria-haspopup="listbox"
        aria-expanded={open}
        onClick={() => { if (!disabled) setOpen(o => !o) }}
      >
        {/* spec-093: the runtime tag rides on the desktop model pill so "which model on which
            subscription" is one glance; the mobile composer already has the tag pill beside it. */}
        {isDown && runtimeTag && (
          <RuntimeTagChip tag={runtimeTag} title={`Runs on ${runtimeLabel || runtimeTag} — change it in the usage pill`} />
        )}
        {planMode ? '🗺 ' : ''}{askMode && !planMode ? '🙋 ' : ''}{ultracode ? '⚡ ' : ''}{currentLabel}{tag ? ` · ${tag}` : ''}
      </button>
      {open && (
        <div
          className={`composer-modelthink-menu${isDown ? ' down fixed' : ''}`}
          role="listbox"
          style={isDown && fixedPos ? { position: 'fixed', top: fixedPos.top, right: fixedPos.right, bottom: 'auto' } : undefined}
        >
          {/* spec-093: the runtime (engine x subscription) is chosen ONLY in the usage pill,
              next to its percentages — this menu is what runs, not who pays. */}
          <div className="composer-modelthink-sec">
            {adapter ? `${providerName} model (this chat)` : t['chat.model_hint']}
          </div>
          {modelList.map(m => (
            <div
              key={m.value}
              role="option"
              aria-selected={m.value === model}
              className={`chat-think-option${m.value === model ? ' selected' : ''}`}
              onMouseDown={e => { e.preventDefault(); onModelChange(m.value); setOpen(false) }}
            >
              {m.label}
            </div>
          ))}
          {hasThinkControl && <div className="composer-modelthink-sec">{t['chat.think_mode_label']}</div>}
          {(!hasThinkControl ? [] : adapter
            ? THINK_MODES.filter(m => !reasoningLevels || reasoningLevels.includes(m.value))
            : THINK_MODES.filter(m => m.value !== 'ultra')).map(m => {
            // Ultracode pins effort to xhigh — grey out the manual ladder while it's on.
            const inert = ultracode
            return (
              <div
                key={m.value}
                role="option"
                aria-selected={m.value === thinkValue}
                className={`chat-think-option${m.value === thinkValue ? ' selected' : ''}`}
                style={inert ? { opacity: 0.4, pointerEvents: 'none' } : undefined}
                onMouseDown={e => { e.preventDefault(); if (inert) return; onThinkChange(m.value); setOpen(false) }}
              >
                {m.label}
              </div>
            )
          })}
          {/* spec-080: Plan mode toggle — read-only planning + approval gate. Placed ABOVE
              ultracode: on a phone the menu scrolls, and the bottom section is the one that
              falls below the fold (QA finding — the row was undiscoverable at 390×844). */}
          <div className="composer-modelthink-sec">{t['chat.plan_label']}</div>
          <div
            role="option"
            aria-selected={planMode}
            className={`chat-think-option plan-row${planMode ? ' selected' : ''}`}
            data-testid="plan-row"
            title={planLocked ? t['chat.plan_locked_hint']
                   : !planModeSupported ? t['chat.plan_unsupported'].replace('{provider}', providerName)
                   : t['chat.plan_hint']}
            /* Same shape as the ask row: greyed = "cannot turn ON here"; a flag that is already
               ON (carried over from another runtime) can always be turned OFF, otherwise every
               send would be refused with no way to clear it. */
            style={planLocked || (!planModeSupported && !planMode) ? { opacity: 0.4, pointerEvents: 'none' }
              : !planModeSupported ? { opacity: 0.65 } : undefined}
            onMouseDown={e => {
              e.preventDefault()
              if (planLocked) return
              if (!planModeSupported && !planMode) return
              onPlanModeChange(!planMode)
            }}
          >
            <span>🗺 {t['chat.plan_toggle']}</span>
            <span className="ultracode-state">{planMode ? 'ON' : 'OFF'}</span>
          </div>
          {/* spec-082 A: Ask mode — per-tool approval. Mutually exclusive with plan mode
              (plan wins server-side), and Claude-only: the gate IS a can_use_tool callback. */}
          <div className="composer-modelthink-sec">{t['chat.ask_label']}</div>
          <div
            role="option"
            aria-selected={askMode}
            className={`chat-think-option plan-row${askMode && !planMode ? ' selected' : ''}`}
            data-testid="ask-row"
            title={planMode ? t['chat.ask_plan_conflict']
                   : !askModeSupported ? t['chat.ask_unsupported'].replace('{provider}', providerName) : t['chat.ask_hint']}
            /* spec-092: a runtime that cannot honour ask-mode greys the row but must NOT make
               it inert while the flag is ON — the picker can move a chat onto such a runtime
               with the flag already set, and a row with pointer-events:none would leave the
               operator no way to clear it while every send is refused. Greyed = "cannot turn
               ON here"; turning OFF always works. */
            style={planMode || (!askModeSupported && !askMode)
              ? { opacity: 0.4, pointerEvents: 'none' }
              : (!askModeSupported ? { opacity: 0.65 } : undefined)}
            onMouseDown={e => {
              e.preventDefault()
              if (planMode) return
              if (!askModeSupported && !askMode) return
              onAskModeChange(!askMode)
            }}
          >
            <span>🙋 {t['chat.ask_toggle']}</span>
            <span className="ultracode-state">{askMode && !planMode ? 'ON' : 'OFF'}</span>
          </div>
          {/* spec-058: Ultracode mode toggle — xhigh effort + sub-agent fan-out.
              spec-080 C4: mutually exclusive with plan mode (plan wins server-side) —
              grey it out while planning so the conflict is visible, not silent. */}
          <div className="composer-modelthink-sec">{adapter ? `${providerName} multi-agent` : t['chat.ultracode_label']}</div>
          <div
            role="option"
            aria-selected={ultracode}
            className={`chat-think-option ultracode-row${ultracode ? ' selected' : ''}`}
            data-testid="multi-agent-row"
            title={planMode ? t['chat.plan_ultracode_conflict']
                   : !multiAgentSupported ? t['chat.multi_agent_unsupported'].replace('{provider}', providerName)
                   : adapter ? adapterMultiAgentHint : t['chat.ultracode_hint']}
            style={planMode || (!multiAgentSupported && !ultracode) ? { opacity: 0.4, pointerEvents: 'none' } : undefined}
            onMouseDown={e => {
              e.preventDefault()
              if (planMode) return
              if (!multiAgentSupported && !ultracode) return
              onUltracodeChange(!ultracode)
            }}
          >
            <span>⚡ {adapter ? 'Multi-agent mode' : t['chat.ultracode_toggle']}</span>
            <span className="ultracode-state">{ultracode ? 'ON' : 'OFF'}</span>
          </div>
          <div className="composer-modelthink-note">
            {planMode ? t['chat.plan_hint'] : (adapter ? adapterMultiAgentHint : t['chat.ultracode_hint'])}
          </div>
        </div>
      )}
    </div>
  )
})

// ─── RunStatusBar ─────────────────────────────────────────────────────────────
// Isolated ticker so the parent ChatTab does NOT re-render on each second tick
// while a run is active.

interface RunStatusBarProps {
  run: RunIndicator
  serverStartedAt: number | null
  queueLen: number
  subagents: SubagentEntry[]
  monitorCount: number
}

// Compact single-line run indicator (~28px). Stop lives in the composer now; sub-agents
// fold into an expandable disclosure (tap the ⚙ chip) instead of an always-open tall lane.
const RunStatusBar = memo(function RunStatusBar({
  run,
  serverStartedAt,
  queueLen,
  subagents,
  monitorCount,
}: RunStatusBarProps) {
  // Own tick state — only this small component re-renders every second.
  const [tick, setTick] = useState<number>(Date.now())
  const [expanded, setExpanded] = useState(false)
  // spec-085 Phase 3: which agent row's live transcript peek is open (task_id or null).
  const [openAgent, setOpenAgent] = useState<string | null>(null)

  useEffect(() => {
    const id = setInterval(() => setTick(Date.now()), 1000)
    return () => clearInterval(id)
  }, [])

  const timerBase = serverStartedAt ?? run.startedAt
  const elapsedSec = (tick - timerBase) / 1000
  const silenceSec = (tick - run.lastEventAt) / 1000
  // spec-088: a tool in flight is not silence — a healthy 3-minute Bash/WebFetch used to
  // escalate to "hung?" with no way back. Only "no tool, no events" escalates.
  const tool = run.currentTool
  const quiet = !tool
  const lvl = quiet && silenceSec > 120 ? 'silence-red' : quiet && silenceSec > 30 ? 'silence-yellow' : 'silence-ok'
  let label: string
  if (tool) {
    const hint = toolHint(tool)
    label = hint ? `${tool.name} · ${hint}` : tool.name
  } else if (silenceSec < 3 && elapsedSec > 1) {
    label = t['chat.status_writing']
  } else {
    label = run.source === 'bg' ? t['chat.status_bg_running']
      : run.source === 'card' ? t['chat.status_card_running'] : t['chat.status_thinking']
  }

  const runningAgents = subagents.filter(s => s.status === 'running').length
  const hasAgents = subagents.length > 0

  return (
    <div className="chat-runbar-wrap">
      <div className={`chat-status-bar ${lvl}`}>
        {/* Pulsing dot replaces emoji icon — color inherits from bar state via CSS */}
        <span className="chat-status-pulse" aria-hidden="true" />
        {/* flex:1 on text truncates long tool names instead of pushing siblings right */}
        <span className="chat-status-text">{label}</span>
        <span className="chat-status-time">{formatDuration(elapsedSec)}</span>
        {quiet && silenceSec > 30 && (
          <span className="chat-status-silence">
            ⚠ {formatDuration(silenceSec)}{silenceSec > 120 && ' · hung?'}
          </span>
        )}
        {hasAgents && (
          <button
            className="chat-runbar-chip"
            onClick={() => setExpanded(e => !e)}
            title={t['chat.subagent_lane_label']}
            aria-expanded={expanded}
          >
            ⚙ {runningAgents > 0 ? `${runningAgents}/${subagents.length}` : subagents.length}
            <span className="chat-runbar-caret" style={{ transform: expanded ? 'rotate(90deg)' : 'none' }}>›</span>
          </button>
        )}
        {monitorCount > 0 && (
          <span className="chat-runbar-chip static" title="Background monitors">▦ {monitorCount}</span>
        )}
        {queueLen > 0 && (
          <span className="chat-status-queue" title={`${queueLen} message(s) queued, will send automatically`}>
            ⏭ {queueLen}
          </span>
        )}
      </div>
      {expanded && hasAgents && (
        <div className="chat-runbar-agents">
          {subagents.map(sa => {
            const hasText = (sa.transcript?.length ?? 0) > 0
            const open = openAgent === sa.task_id && hasText
            return (
              <div key={sa.task_id}>
                <div
                  className={`chat-runbar-agent-row${hasText ? ' has-transcript' : ''}`}
                  onClick={() => { if (hasText) setOpenAgent(o => o === sa.task_id ? null : sa.task_id) }}
                  role={hasText ? 'button' : undefined}
                  aria-expanded={hasText ? open : undefined}
                >
                  <span>{sa.status === 'completed' ? '✓' : sa.status === 'failed' ? '✗' : '⚙'}</span>
                  <span className="chat-runbar-agent-desc" title={sa.activity ?? undefined}>
                    {sa.description || sa.task_id}
                  </span>
                  {sa.last_tool_name && sa.status === 'running' && (
                    <span className="chat-runbar-agent-tool">↳ {sa.last_tool_name}</span>
                  )}
                  {hasText && (
                    <span className="chat-runbar-agent-peek" style={{ transform: open ? 'rotate(90deg)' : 'none' }}>›</span>
                  )}
                </div>
                {/* spec-085 Phase 3: live nested-transcript peek — forwarded sub-agent text */}
                {open && (
                  <div className="chat-runbar-agent-transcript">
                    {sa.transcript!.join('\n\n')}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
})

// ─── ChatTab ──────────────────────────────────────────────────────────────

// Distance from the scroll container bottom (px) within which the user is considered "pinned".
const SCROLL_PIN_THRESHOLD = 80

/** True on touch devices — `pointer: coarse` or `ontouchstart` present. */
const isTouchDevice: boolean =
  typeof window !== 'undefined' &&
  (window.matchMedia?.('(pointer: coarse)').matches || 'ontouchstart' in window)

// Multichat UI switch. It was hidden for a while (operator decision 2026-07-02) and turned back
// on later — the comment used to still say "hidden", which is how the tab bar ended up looking
// abandoned while it was in fact live. Flip to false to hide the chat tab-bar (tabs / + new /
// rename / close); the backend (chats.json, per-chat sessions, /api/.../chats) stays intact
// either way and the client keeps sending its chat_id.
const SHOW_MULTICHAT_UI: boolean = true

export function ChatTab({ project, onProjectsReload, isActive, collapsed, onToggleCollapse, chatMax, onToggleChatMax, chromeCollapsed, onOpenCard, discussCard, onDiscussConsumed, models, chatsNonce }: Props) {
  const projectId = project.id

  // Card b6f5cc: background-task monitors (long-running shells / Monitor / Workflow tasks).
  const { monitors, dismiss: dismissMonitor } = useMonitors(projectId, isActive ?? true)

  // ─── Spec-037: multi-chat tabs ────────────────────────────────────────────
  const [chats, setChats] = useState<Chat[]>([])
  const [activeChatId, setActiveChatId] = useState<string | null>(null)
  // Rename-in-place: null when not renaming, chat id when editing
  const [renamingChatId, setRenamingChatId] = useState<string | null>(null)
  const [renameValue, setRenameValue] = useState('')
  // spec-093: the registry comes from the shared runtime store (polled, refetched on focus and
  // after any switch). It used to be fetched ONCE at mount, so the menu's "default" marker kept
  // naming the subscription that was active when the chat opened.
  // Narrow subscriptions: the registry and the default account id only — the percentages are
  // read by the pill and the model menu themselves, so a usage poll never re-renders this tab.
  const providerRegistry = useRuntimeProviders()
  const globalAccount = useGlobalAccountId()
  const [newChatOpen, setNewChatOpen] = useState(false)
  const [newChatProvider, setNewChatProvider] = useState<Provider>('claude')
  const [newChatModel, setNewChatModel] = useState('')
  // The server's refusal of a create (e.g. "grok is not enabled for this project"), shown in
  // the dialog it belongs to instead of being swallowed.
  const [newChatError, setNewChatError] = useState('')
  const [chatsLoaded, setChatsLoaded] = useState(false)
  const [hydratedChatId, setHydratedChatId] = useState<string | null>(null)
  const [newChatName, setNewChatName] = useState('')
  // Background-tab activity, keyed by chat id: 'running' while a turn that belongs to another
  // chat of this project is in flight, 'ready' once it finished without the operator watching.
  // Fed by the activity bus (events carry chat_id) — same signal the project tab bar shows.
  const [chatActivity, setChatActivity] = useState<Record<string, 'running' | 'ready'>>({})

  // Load chats on project change
  useEffect(() => {
    let cancelled = false
    setChatsLoaded(false)
    api.chats(projectId).then(res => {
      if (cancelled) return
      setChats(res.chats)
      setActiveChatId(res.active)
    }).catch(() => { /* non-critical — legacy chat remains available */ })
      .finally(() => { if (!cancelled) setChatsLoaded(true) })
    return () => { cancelled = true }
  }, [projectId])

  // A subscription was turned off or on (in any window): the server now masks or restores this chat's pin.
  const accountIds = useSubscriptionIds()
  const seenAccountIds = useRef('')
  useEffect(() => {
    const before = seenAccountIds.current
    if (accountIds) seenAccountIds.current = accountIds
    if (!before || !accountIds || before === accountIds) return
    let cancelled = false
    api.chats(projectId).then(res => { if (!cancelled) setChats(res.chats) })
      .catch(() => { /* the next project switch re-reads them */ })
    return () => { cancelled = true }
  }, [projectId, accountIds])

  // A go link switched the active chat on the server while this tab was already mounted. Not the
  // effect above: that one drops chatsLoaded, which blanks the feed and the composer for a moment.
  useEffect(() => {
    if (!chatsNonce) return
    let cancelled = false
    api.chats(projectId).then(res => {
      if (cancelled) return
      setChats(res.chats)
      setActiveChatId(res.active)
    }).catch(() => { /* the next project switch re-reads them */ })
    return () => { cancelled = true }
  }, [projectId, chatsNonce])

  // The effective chat id: activeChatId from server (null until loaded = render nothing special)
  const effectiveChatId = activeChatId ?? ''
  const activeChat = chats.find(c => c.id === effectiveChatId)
  const activeProvider: Provider = activeChat?.provider ?? 'claude'
  // File rewind is the Claude SDK's checkpointing. An adapter's history rows also carry a `uuid`
  // (search anchors need a stable id) but there is no checkpoint behind it: the button could only fail.
  const canRewindFiles = !isAdapterProvider(activeProvider)
  const activeModelRaw = activeChat?.model || project.model
  // spec-092: the model is a per-chat pin for EVERY provider now, so an adapter (Codex, Grok)
  // gets its real model list instead of the single frozen row it used to show ("pinned to this chat" was
  // literally true: there was nothing else to click). Falls back to the current value alone
  // when the registry has not loaded — an empty list would look like "no models exist".
  const activeRegistryRow = providerRegistry.find(p => p.provider === activeProvider)
  const activeRegistryModels = activeRegistryRow?.models ?? []
  // A local backend serves its OWN model names (`qwen3.8:27b-q4_K_M`), which have nothing to
  // do with the cloud aliases — showing the cloud list there would offer picks the server
  // rejects as "does not belong to backend 'ollama'".
  const effectiveBackend = project.backend || activeChat?.backend || ''
  const backendModels = activeProvider === 'claude' && effectiveBackend
    ? providerRegistry.find(p => p.provider === 'claude')
        ?.backends?.find(b => b.id === effectiveBackend)?.models
    : undefined
  const activeModel = (backendModels?.length
    && !backendModels.some(m => m.value === activeModelRaw))
    ? backendModels[0].value
    : activeModelRaw
  // spec-099 A2: a local model's window comes with its registry row, so the meter is right in a
  // fresh chat and the moment a chat is switched over. undefined = cloud chat, null = unknown.
  const isLocalChat = activeProvider === 'claude' && !!effectiveBackend
  const localWindow = localContextWindow(isLocalChat, backendModels, activeModel)
  const activeProviderModels = backendModels?.length
    ? backendModels.map(m => ({ value: m.value, label: m.label }))
    : isAdapterProvider(activeProvider)
      ? (activeRegistryModels.length
          ? activeRegistryModels.map(m => ({ value: m.value, label: m.label }))
          : [{ value: activeModel, label: activeModel }])
      : models
  // Reasoning levels are per-model rows of the live registry for EVERY adapter provider.
  const activeReasoningLevels = isAdapterProvider(activeProvider)
    ? activeRegistryModels.find(m => m.value === activeModel)?.reasoning_levels as ThinkMode[] | undefined
    : undefined
  const activeDefaultReasoning = isAdapterProvider(activeProvider)
    ? activeRegistryModels.find(m => m.value === activeModel)?.default_reasoning as ThinkMode | undefined
    : undefined
  // ─── spec-092/093: the runtime dimension (engine x subscription) ────────────
  // Rows come from the shared runtime store (lib/runtimeStatus), the same list the top pill
  // renders — one key scheme, one tag per runtime, one set of percentages. Claude contributes
  // one row per account; an account whose credentials are missing/expired is listed and
  // greyed, not hidden: an invisible account is indistinguishable from one never set up.
  // The chain chat -> project -> global -> main lives in effectiveRuntimeKey(): assuming
  // "main" anywhere would highlight Main while the turn spends Work.
  // spec-092 P3: a project pinned to a backend outranks every chat in it, so the rows that
  // would move a chat off that backend must be visibly unavailable — not merely refused on
  // click. A greyed row with a reason is the honest UI; a clickable one that 409s is not.
  const projectBackendPin = project.backend || ''
  // Tags and availability only (no usage): the percentages live in the usage pill.
  const runtimeRows: RuntimeRow[] = React.useMemo(
    () => buildRuntimeRows(providerRegistry, null),
    [providerRegistry],
  )
  const runtimeChoices: RuntimeChoice[] = React.useMemo(() => runtimeRows.map(row => {
    const offProjectBackend = !!projectBackendPin && row.key !== `claude::${projectBackendPin}`
    return {
      key: row.key,
      // The strip and the handoff marker name runtimes by this label, so an adapter's comes
      // from the provider table (never a per-provider literal here).
      label: runtimeName(row),
      provider: row.provider,
      // Always an EXPLICIT id, never null-as-"inherit": a pick from a row is a pin. The
      // separate "Follow default" action is the only thing that sends null.
      account: row.account,
      backend: row.backend,
      available: row.available && !offProjectBackend,
      reason: offProjectBackend
        ? `this project is pinned to the ${projectBackendPin} backend (Settings → Inference backend)`
        : row.reason,
      defaultModel: row.defaultModel,
      row,
    }
  }), [runtimeRows, projectBackendPin])
  // A project pinned to a logged-out account is served by the global one (accounts.resolve).
  const unusable = React.useMemo(() => unusableAccounts(providerRegistry), [providerRegistry])
  const codexDefault = defaultCodexAccount(providerRegistry)
  const activeRuntimeKey = effectiveRuntimeKey(activeChat, project, globalAccount, unusable, codexDefault)
  const activeRuntimeChoice = runtimeChoices.find(r => r.key === activeRuntimeKey)
  const inheritedKey = inheritedRuntimeKey(project, globalAccount, unusable)
  const activeChatPinned = chatIsPinned(activeChat)
  // The backend the chat actually runs on — the project pin wins at run time, so it wins here.
  const activeBackend = projectBackendPin || activeChat?.backend || ''
  // What the CURRENT runtime can actually honour. The server refuses a turn that requests a
  // capability its runtime lacks (409), so the send must not ask for one — a flag left over
  // in localStorage from before a provider switch would otherwise make every send fail.
  // Absent registry (offline / fetch failure) = assume capable, same fail-soft as the model
  // list: refusing to send because a DISPLAY fetch failed would be the worse bug.
  const activeCapabilities = providerRegistry.find(p => p.provider === activeProvider)?.capabilities
  const askModeSupportedRef = useRef<boolean>(true)
  useEffect(() => {
    askModeSupportedRef.current = activeCapabilities ? !!activeCapabilities.ask_mode : true
  }, [activeCapabilities])
  const composerReady = chatsLoaded && hydratedChatId === effectiveChatId

  // Track the active chat's session_id via a ref so hydrateFromServer can pass it
  // to sessionHistory without stale-closure issues (ref is always fresh at call time).
  // This allows the frontend to fetch the correct transcript independently of ctx["sessions"].
  const activeSessionIdRef = useRef<string | null>(null)
  useEffect(() => {
    const chat = chats.find(c => c.id === effectiveChatId)
    // A switched chat retains Claude's id for switching back. Supplying it explicitly
    // here would select the Claude reader even when another provider is active.
    activeSessionIdRef.current = isAdapterProvider(chat?.provider) ? null : chat?.session_id ?? null
  }, [chats, effectiveChatId])

  // Always-fresh active chat id. A send may outlive a tab switch (the POST stream is
  // disconnect-resilient server-side), and its late catch/finally must NOT write to a canvas
  // that now belongs to a different chat.
  const effectiveChatIdRef = useRef<string>('')
  useEffect(() => { effectiveChatIdRef.current = effectiveChatId }, [effectiveChatId])

  const [messages, setMessages] = useState<ChatMessage[]>([])
  // Scroll-back pages above the hydrated window (lib/historyPaging). Kept apart from `messages`
  // because every hydrate replaces `messages` wholesale; the feed renders older + messages.
  const [olderMsgs, setOlderMsgs] = useState<ChatMessage[]>([])
  const olderRef = useRef<ChatMessage[]>([])
  // spec-098 P4: earliest turn-mark start (epoch ms) of the shown session; null = nothing can be
  // forgotten from here. Refreshed by every history window we adopt.
  const [forgetFromMs, setForgetFromMs] = useState<number | null>(null)
  const [forgetTurn, setForgetTurn] = useState<{ anchor: ForgetAnchor } | null>(null)
  const setOlder = useCallback((next: ChatMessage[]) => {
    olderRef.current = next
    setOlderMsgs(next)
  }, [])
  // Session and first position of the last hydrated window — the cursor for the next page.
  const historySessionRef = useRef<string | null>(null)
  const historyProviderRef = useRef<Provider>('claude')
  const windowStartRef = useRef<number | null>(null)
  // `prev_session` of every session whose first message the feed has reached ('' = the chat has
  // no session yet): where scrolling back crosses a context reset.
  const prevOfRef = useRef<Map<string, PrevSession | null>>(new Map())
  const prevOf = useCallback((sid: string | null) => prevOfRef.current.get(sid ?? ''), [])
  const loadingOlderRef = useRef(false)
  const [loadingOlder, setLoadingOlder] = useState(false)
  // Empty the feed AND forget the window it showed. Clearing only the rows left the refs on the
  // old session's window, so the fill-a-short-feed effect below read the emptied feed as that
  // window and paged up into its earlier messages — or across into the session BEFORE it — until
  // the next hydrate landed: a Reset with handoff showed an older session for as long as the
  // summary took to build. With no known window, nextOlder() fetches nothing.
  const clearFeed = useCallback(() => {
    setMessages([])
    setOlder([])
    historySessionRef.current = null
    windowStartRef.current = null
  }, [setOlder])
  // Feed geometry captured right before a page is prepended, so the view stays on the same message.
  const olderAnchorRef = useRef<{ height: number; top: number } | null>(null)
  const [pendingHandoff, setPendingHandoff] = useState<string | null>(null)
  const [contextTokens, setContextTokens] = useState<number | null>(null)
  // What the server reports for the cloud runtimes; a local chat reads `localWindow` instead, and
  // never writes here, so switching back to a cloud chat finds its own numbers.
  const [servedWindow, setContextWindow] = useState<number>(1_000_000)
  const contextWindow = localWindow ?? servedWindow
  const contextMax = localWindow === null ? '?' : formatMax(contextWindow)
  // Two-tier cost-management thresholds (delivered by the backend; defaults match webapp.py).
  // CONTEXT_WARN_YELLOW = 300K (yellow banner), CONTEXT_WARN_RED = 500K (red banner).
  // These are ABSOLUTE cost values, NOT fractions of the 1M window.
  // Mirrors webapp.py CONTEXT_WARN_YELLOW / CONTEXT_WARN_RED (1M-window era: 500K / 700K).
  const CONTEXT_WARN_YELLOW_DEFAULT = 500_000
  const CONTEXT_WARN_RED_DEFAULT    = 700_000
  const [servedWarnAt, setContextWarnAt] = useState<number>(CONTEXT_WARN_YELLOW_DEFAULT)
  const [servedWarnRed, setContextWarnRed] = useState<number>(CONTEXT_WARN_RED_DEFAULT)
  const contextWarnAt = localWindow ? Math.round(localWindow * LOCAL_WARN_AT) : servedWarnAt
  const contextWarnRed = localWindow ? Math.round(localWindow * LOCAL_WARN_RED) : servedWarnRed
  // Auto-compaction threshold (CONTEXT_ROTATE_AT, opt-in per chat) — named on the composer toggle.
  const [contextRotateAt, setContextRotateAt] = useState<number>(750_000)
  // Narrow-viewport flag: on mobile the context/model/think cluster is rendered inside
  // the composer bar (.composer-meta); on desktop it stays in the top session bar.
  const [isMobile, setIsMobile] = useState<boolean>(
    () => typeof window !== 'undefined' && !!window.matchMedia?.('(max-width: 768px)').matches,
  )
  // Context-state popover (the 🔥/❄ icon in the composer bar) open flag.
  const [ctxOpen, setCtxOpen] = useState(false)
  // T1: "+" tools menu open flag (mobile composer).
  const [showToolsMenu, setShowToolsMenu] = useState(false)
  const [input, setInput] = useState('')
  // The chat whose draft the composer holds: '' while the chat list is loading, null before mount.
  const draftChatIdRef = useRef<string | null>(null)
  // The draft restored from the per-project fallback key while no chat id was known.
  const fallbackDraftRef = useRef('')
  const [streaming, setStreaming] = useState(false)
  const [error, setError] = useState('')
  const [changingModel, setChangingModel] = useState(false)
  // Thinking mode selector — persisted per-chat in localStorage; default = "default"
  // Spec-037: key is <projectId>:<chatId> so each chat has its own setting.
  const [thinkMode, setThinkMode] = useState<ThinkMode>(() => {
    try {
      return coerceThinkMode(localStorage.getItem(thinkModeStorageKey(projectId, effectiveChatId || undefined)))
    } catch { /* localStorage unavailable */ }
    return DEFAULT_THINK_MODE
  })
  useEffect(() => {
    if (!isAdapterProvider(activeProvider) || !activeReasoningLevels?.length) return
    if (!activeReasoningLevels.includes(thinkMode)) {
      setThinkMode(activeDefaultReasoning && activeReasoningLevels.includes(activeDefaultReasoning)
        ? activeDefaultReasoning
        : activeReasoningLevels[0])
    }
  }, [activeProvider, activeReasoningLevels, activeDefaultReasoning, thinkMode])
  // spec-058: Ultracode mode — per-chat toggle, persisted in localStorage (mirrors thinkMode).
  const [ultracode, setUltracode] = useState<boolean>(() => {
    try {
      return localStorage.getItem(ultracodeStorageKey(projectId, effectiveChatId || undefined)) === '1'
    } catch { /* localStorage unavailable */ }
    return false
  })
  // T3: Auto-rotate at 280K — per-chat/per-project toggle, default OFF (operator found always-on
  // rotation disruptive, 2026-07-13); enable per project with '1'. Absent/'0' = off.
  const [autoRotate, setAutoRotate] = useState<boolean>(() => {
    try {
      return localStorage.getItem(autoRotateStorageKey(projectId, effectiveChatId || undefined)) === '1'
    } catch { /* localStorage unavailable */ }
    return false
  })
  // spec-080: Plan mode — per-chat toggle, persisted in localStorage (mirrors ultracode).
  const [planMode, setPlanMode] = useState<boolean>(() => {
    try {
      return localStorage.getItem(planModeStorageKey(projectId, effectiveChatId || undefined)) === '1'
    } catch { /* localStorage unavailable */ }
    return false
  })
  // spec-082 A: Ask mode — per-chat toggle, default OFF (board/card runs stay full-auto).
  const [askMode, setAskMode] = useState<boolean>(() => {
    try {
      return localStorage.getItem(askModeStorageKey(projectId, effectiveChatId || undefined)) === '1'
    } catch { /* localStorage unavailable */ }
    return false
  })
  // ─── spec-092 runtime switch: state + always-fresh mirrors ─────────────────
  // The handlers below are memoized on `projectId` alone (they outlive a tab switch and a
  // send), so everything else they read comes through a ref — the same stale-closure rule
  // effectiveChatIdRef already documents a few lines up.
  const [runtimeBusy, setRuntimeBusy] = useState(false)
  const [runtimeError, setRuntimeError] = useState('')
  // spec-092 P2: a PROVIDER crossing stops for confirmation. The other engine keeps its
  // conversation in a different store, so it starts cold — and the operator must see (and be
  // able to edit) what gets carried over before it is sent, because a wrong "standing
  // constraint" quoted into the next engine is believed as fact.
  const [handoffDraft, setHandoffDraft] = useState<
    { choice: RuntimeChoice; from: string; text: string; constraints: string[]; files: string[]; unreplayed: number } | null
  >(null)
  const [handoffBusy, setHandoffBusy] = useState(false)
  const chatsRef = useRef<Chat[]>([])
  const activeProviderRef = useRef<Provider>('claude')
  const activeModelRef = useRef<string>('')
  const askModeRef = useRef<boolean>(false)
  useEffect(() => { chatsRef.current = chats }, [chats])
  useEffect(() => { activeProviderRef.current = activeProvider }, [activeProvider])
  useEffect(() => { activeModelRef.current = activeModel }, [activeModel])
  useEffect(() => { askModeRef.current = askMode }, [askMode])
  const providerRegistryRef = useRef<AgentProviderInfo[]>([])
  useEffect(() => { providerRegistryRef.current = providerRegistry }, [providerRegistry])
  const messagesRef = useRef<ChatMessage[]>([])
  useEffect(() => { messagesRef.current = messages }, [messages])
  const activeBackendRef = useRef<string>('')
  useEffect(() => { activeBackendRef.current = activeBackend }, [activeBackend])
  // The label of the row currently in effect — what the crossing strip names as "from".
  const activeRuntimeLabelRef = useRef<string>('Claude')
  useEffect(() => {
    activeRuntimeLabelRef.current =
      runtimeChoices.find(r => r.key === activeRuntimeKey)?.label || activeProvider
  }, [runtimeChoices, activeRuntimeKey, activeProvider])
  // A refusal is about the pick the operator just made — drop it when the chat changes,
  // otherwise a stale "a turn is still running" sits under a different chat's menu.
  useEffect(() => { setRuntimeError('') }, [effectiveChatId])

  // spec-089 §5: 🎯 goal chip — client-side memory of the operator's last /goal <text> send
  // (see goalStorageKey's doc comment for why this can't be server-driven).
  const [goalText, setGoalText] = useState<string | null>(() => {
    try {
      return localStorage.getItem(goalStorageKey(projectId, effectiveChatId || undefined))
    } catch { /* localStorage unavailable */ }
    return null
  })
  // spec-089 §5: which exact composer text the "needs idle CLI" banner was dismissed for.
  // Self-resetting: any edit to the composer (or the turn going idle, which drops the
  // banner's own display condition) makes it reappear on its own — no cleanup effect needed.
  const [urgentDismissedText, setUrgentDismissedText] = useState<string | null>(null)
  const [run, setRun] = useState<RunIndicator | null>(null)
  // Spec-035: server-authoritative turn start timestamp (epoch ms).
  // Set from /live started_at; null when not available (falls back to run.startedAt).
  const [serverStartedAt, setServerStartedAt] = useState<number | null>(null)
  // Spec-035: sub-agent lane — live state of spawned sub-agents in the current turn.
  const [subagents, setSubagents] = useState<SubagentEntry[]>([])
  // Ref for deduplication: "task_id:subtype" keys seen via the POST stream, so bus
  // does not double-render the same subagent event on the originating tab.
  const seenSubagentKeysRef = useRef<Set<string>>(new Set())
  // Spec-052: dedup board events by "card_id:event:ts" — SSE reconnects replay persisted events.
  const seenBoardEventKeysRef = useRef<Set<string>>(new Set())
  // Spec-052 Phase 3: the card this chat is working on (banner above the feed).
  // tick and cacheTick state removed — now owned by RunStatusBar and CacheCountdownBadge
  // child components to prevent the message list from re-rendering every second.

  const bottomRef = useRef<HTMLDivElement>(null)
  // feedRef: the scrollable .chat-feed container — used for stick-to-bottom logic.
  const feedRef = useRef<HTMLDivElement>(null)
  // pinnedRef: true when the user is scrolled within SCROLL_PIN_THRESHOLD of the bottom.
  // A ref (not state) so scroll-event updates don't trigger re-renders.
  const pinnedRef = useRef<boolean>(true)
  // showNewMsgPill: shows the "↓ New messages" button when unpinned and new content arrives.
  const [showNewMsgPill, setShowNewMsgPill] = useState<boolean>(false)
  // Tool-call spoiler: ids of message bubbles the operator expanded (collapsed by default).
  // Ephemeral UI state — not persisted, so it naturally resets on reload/chat switch.
  const [expandedToolGroups, setExpandedToolGroups] = useState<Set<string>>(new Set())
  const toggleToolGroup = useCallback((id: string) => {
    setExpandedToolGroups(prev => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }, [])
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const abortRef = useRef<AbortController | null>(null)
  const busActiveRef = useRef<boolean>(false)
  // Tracks the SERVER's running state (from /live poll), independent of busActiveRef.
  // busActiveRef is "are WE rendering this turn"; this is "is a turn running server-side
  // for this chat". Lets the poll detect a turn that ran+finished without us ever adopting
  // it (missed run_start / RC#2 auto-continue) so we can pull its answer in. (card 3f7ada)
  const wasServerRunningRef = useRef<boolean>(false)
  // Server-backed message queue: replaces the old client-only queueRef.
  // Survives page reload via GET /api/projects/{id}/chat/queue on mount.
  interface QueueItem { id: string; text: string; created_at: number }
  const [queueItems, setQueueItems] = useState<QueueItem[]>([])
  const [queueEditId, setQueueEditId] = useState<string | null>(null)
  const [queueEditText, setQueueEditText] = useState<string>('')

  // The server-side queue is the ONE authority on what is still pending: reconcile the
  // bubbles' pending mark against it on every change. This is what clears the mark when the
  // item drains into a real turn, when Stop empties the queue, or when a row is deleted from
  // the panel — without it, a bubble could sit "queued" forever, which is the next bug report.
  useEffect(() => {
    const pending = new Set(queueItems.map(i => i.text))
    setMessages(prev => {
      let changed = false
      const next = prev.map(m => {
        if (m.role !== 'user') return m
        const shouldBeQueued = pending.has(m.text)
        if (!!m.queued === shouldBeQueued) return m
        changed = true
        return { ...m, queued: shouldBeQueued }
      })
      return changed ? next : prev
    })
  }, [queueItems])
  const streamingRef = useRef(false)
  // spec-063 Stage 2a: highest seq already APPLIED to the canvas. The activity stream is the
  // single render source for every turn (own sends included); this ref is the only dedup —
  // an event with seq <= lastApplied was already rendered (hydrate replay seeds it).
  const lastAppliedSeqRef = useRef<number>(-1)
  // A reload can observe a completed transcript and a slightly older /live
  // snapshot in the same Promise.all. In that case the transcript is canonical;
  // ignore the stale turn's remaining bus frames until its run_end arrives.
  const hydratedCompletedTurnRef = useRef<boolean>(false)
  // Id of the assistant placeholder our latest send opened, until the bus's run_start for that
  // turn claims it. The run_start can arrive after the end of the request has already closed the
  // placeholder (a turn with no text, or an error), and "user bubble + OPEN placeholder" alone
  // then reads as a foreign run that draws the prompt a second time.
  const ownPlaceholderIdRef = useRef<string | null>(null)
  // Last time ANY activity-bus event reached this tab. The /live poll reads it to notice a
  // stream that died silently (see BUS_SILENCE_REPAIR_MS in sync()).
  const lastBusEventAtRef = useRef<number>(Date.now())
  // Spec-041 A3: always-current projectId for use in async drain callbacks.
  const projectIdRef = useRef(projectId)
  projectIdRef.current = projectId
  // Track previous isActive to detect false→true reactivation transitions.
  const prevIsActiveRef = useRef<boolean>(isActive ?? false)

  const [attachments, setAttachments] = useState<Attachment[]>([])
  const [dragOver, setDragOver] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const [showPrompts, setShowPrompts] = useState(false)
  const [showSkills, setShowSkills] = useState(false)
  // Inline "/" skill palette: type "/" in the composer to autocomplete a slash-command (skill).
  // The message is sent verbatim; the SDK's bundled CLI expands "/name" itself (verified), so this
  // needs no backend — it just makes the already-working slash-commands discoverable + typeable.
  const [slashSkills, setSlashSkills] =
    useState<Array<{ name: string; description: string; section: 'project' | 'global' }> | null>(null)
  const [slashIdx, setSlashIdx] = useState(0)
  const [slashDismissed, setSlashDismissed] = useState(false)
  const [deferToast, setDeferToast] = useState<string | null>(null)
  // One-click "after reset" button state
  const [deferAfterResetBusy, setDeferAfterResetBusy] = useState(false)
  // Pending deferred runs chip: count + modal + records
  const [pendingDeferred, setPendingDeferred] = useState<unknown[]>([])
  const [showPendingDeferred, setShowPendingDeferred] = useState(false)
  // Inline edit state for the deferred-runs management modal
  const [editingDeferredId, setEditingDeferredId] = useState<string | null>(null)
  const [editDeferredPrompt, setEditDeferredPrompt] = useState('')
  const [editDeferredMode, setEditDeferredMode] = useState<'time' | 'reset'>('time')
  const [editDeferredDatetime, setEditDeferredDatetime] = useState('')
  // Spec-021/039: manual reset + auto-compact UI state
  const [rotateToast, setRotateToast] = useState<string | null>(null)
  const [rotating, setRotating] = useState(false)
  // Sync & Done: git sync (commit+push) then move a review card to Done in one action.
  const [syncToast, setSyncToast] = useState<string | null>(null)
  const [syncingCard, setSyncingCard] = useState<string | null>(null)
  // Which kind of reset is in progress — drives the progress indicator text.
  const [rotatingKind, setRotatingKind] = useState<'handoff' | 'blank' | null>(null)
  // Bumped whenever the session is reset/rotated so the SessionSelector refetches its list and
  // relabels (its button otherwise keeps showing the now-closed session until the dropdown is opened).
  const [sessionReloadKey, setSessionReloadKey] = useState(0)
  // spec-098: status after a session delete (`main`) and the residue scan's verdict (`residue`).
  // Two lines of one toast: on a small store the verdict arrives over the bus BEFORE the delete
  // request returns, and one shared line let "Session deleted" overwrite "no copies left".
  const [forgetToast, setForgetToast] = useState<{ main?: string; residue?: string } | null>(null)
  const forgetToastTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const pushForgetToast = useCallback((part: { main?: string; residue?: string }) => {
    setForgetToast(cur => ({ ...(cur ?? {}), ...part }))
    if (forgetToastTimer.current) clearTimeout(forgetToastTimer.current)
    forgetToastTimer.current = setTimeout(() => setForgetToast(null), 8000)
  }, [])
  const showForgetToast = useCallback((text: string) => pushForgetToast({ main: text }), [pushForgetToast])
  // spec-042: unified reset-confirm modal (replaces direct no-confirm handleRotate calls)
  const [resetModalOpen, setResetModalOpen] = useState(false)
  // Spec-039: toast shown when native auto-compact fires (kind:"compact" bus event)
  const [compactToast, setCompactToast] = useState(false)
  // Toast shown when a session is auto-rotated to cap re-bill cost (kind:"auto_rotated" bus event)
  const [autoRotatedToast, setAutoRotatedToast] = useState(false)
  // spec-051: pending rate-limit resume prompt (Yes/No + remember). Null = none.
  const [resumePrompt, setResumePrompt] = useState<{ deferredId: string; resetsAt: string } | null>(null)
  const [resumeRemember, setResumeRemember] = useState(false)
  const [resumeBusy, setResumeBusy] = useState(false)
  // spec-080: pending plan-approval card (Approve/Reject + feedback). Null = none.
  const [planPrompt, setPlanPrompt] = useState<{ planId: string; chatId: string | null;
    planText: string; planFilePath?: string | null } | null>(null)
  const [planFeedback, setPlanFeedback] = useState('')
  const [planRejecting, setPlanRejecting] = useState(false)
  const [planBusy, setPlanBusy] = useState(false)
  // spec-082 A: pending per-tool approval card (Allow / Always allow / Deny). Null = none.
  const [toolPrompt, setToolPrompt] = useState<{ decisionId: string; chatId: string | null;
    toolName: string; preview: string } | null>(null)
  const [toolFeedback, setToolFeedback] = useState('')
  const [toolDenying, setToolDenying] = useState(false)
  const [toolBusy, setToolBusy] = useState(false)
  // Live compaction-in-progress indicator: true from compact event until first assistant output or run end.
  const [isCompacting, setIsCompacting] = useState(false)
  // Ref mirror so SSE/bus event closures can read the current value without stale closure issues.
  const isCompactingRef = useRef(false)
  // Fallback safety timer ref — clears the indicator after 120s if no resume event arrives.
  const compactFallbackTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  // Context early-warning banner state.
  // contextWarnFromBackend: set true when the backend sends context_warn=true on a result event.
  // warnDismissedAtTokens: the token count when the user dismissed the banner (null = not dismissed).
  //   The banner re-appears if tokens climb into the escalation zone (≥175K) even after a dismiss.
  const [contextWarnFromBackend, setContextWarnFromBackend] = useState(false)
  const [warnDismissedAtTokens, setWarnDismissedAtTokens] = useState<number | null>(null)
  // Context-token value at the END of the previous completed turn — source for the growth delta.
  // null until a second turn arrives (no delta shown on the first turn).
  const [prevContextTokens, setPrevContextTokens] = useState<number | null>(null)
  // Spec-022/033: cache freshness countdown — unix ms when the last turn completed (null = never)
  const [lastTurnEndMs, setLastTurnEndMs] = useState<number | null>(null)
  // Spec-033: last known cache-hit % seeded from session history on reload (null = no data yet)
  const [lastCacheHitPct, setLastCacheHitPct] = useState<number | null>(null)
  // Spec-043 C: fresh (non-cached) tokens from the last completed turn — indicates "expensive" portion.
  // null until first SSE result; 0 = fully warm; positive = portion billed at full price this turn.
  const [lastFreshTokens, setLastFreshTokens] = useState<number | null>(null)

  // Spec-035 L2: seed the SSE reconnect cursor after /live hydration
  const seedCursor = useSeedCursor()

  // Re-load thinkMode from localStorage when projectId or activeChatId changes (per-chat key)
  useEffect(() => {
    try {
      setThinkMode(coerceThinkMode(localStorage.getItem(thinkModeStorageKey(projectId, effectiveChatId || undefined))))
      return
    } catch { /* localStorage unavailable */ }
    setThinkMode(DEFAULT_THINK_MODE)
  }, [projectId, effectiveChatId])

  // Persist thinkMode to localStorage whenever it changes (per-chat key)
  const handleThinkModeChange = useCallback((mode: ThinkMode) => {
    setThinkMode(mode)
    try { localStorage.setItem(thinkModeStorageKey(projectId, effectiveChatId || undefined), mode) } catch { /* ignore */ }
  }, [projectId, effectiveChatId])

  // spec-058: re-load ultracode from localStorage on project/chat switch (per-chat key)
  useEffect(() => {
    try {
      setUltracode(localStorage.getItem(ultracodeStorageKey(projectId, effectiveChatId || undefined)) === '1')
      return
    } catch { /* localStorage unavailable */ }
    setUltracode(false)
  }, [projectId, effectiveChatId])

  // spec-058: persist ultracode toggle to localStorage (per-chat key)
  const handleUltracodeChange = useCallback((v: boolean) => {
    setUltracode(v)
    try { localStorage.setItem(ultracodeStorageKey(projectId, effectiveChatId || undefined), v ? '1' : '0') } catch { /* ignore */ }
  }, [projectId, effectiveChatId])

  // T3: re-load autoRotate from localStorage on project/chat switch (per-project/per-chat key)
  useEffect(() => {
    try {
      setAutoRotate(localStorage.getItem(autoRotateStorageKey(projectId, effectiveChatId || undefined)) === '1')
      return
    } catch { /* localStorage unavailable */ }
    setAutoRotate(false)
  }, [projectId, effectiveChatId])

  // spec-080: re-load planMode from localStorage on project/chat switch (per-chat key)
  useEffect(() => {
    try {
      setPlanMode(localStorage.getItem(planModeStorageKey(projectId, effectiveChatId || undefined)) === '1')
      return
    } catch { /* localStorage unavailable */ }
    setPlanMode(false)
  }, [projectId, effectiveChatId])

  // spec-082 A: re-load askMode from localStorage on project/chat switch (per-chat key)
  useEffect(() => {
    try {
      setAskMode(localStorage.getItem(askModeStorageKey(projectId, effectiveChatId || undefined)) === '1')
      return
    } catch { /* localStorage unavailable */ }
    setAskMode(false)
  }, [projectId, effectiveChatId])

  // spec-082 A: persist askMode toggle (per-chat key)
  const handleAskModeChange = useCallback((v: boolean) => {
    setAskMode(v)
    try { localStorage.setItem(askModeStorageKey(projectId, effectiveChatId || undefined), v ? '1' : '0') } catch { /* ignore */ }
  }, [projectId, effectiveChatId])

  // spec-089 §5: re-load the goal chip from localStorage on project/chat switch (per-chat key)
  useEffect(() => {
    try {
      setGoalText(localStorage.getItem(goalStorageKey(projectId, effectiveChatId || undefined)))
      return
    } catch { /* localStorage unavailable */ }
    setGoalText(null)
  }, [projectId, effectiveChatId])

  // spec-089 §5: apply the 🎯 goal chip side effect for a just-sent message, if it parses as
  // `/goal <text>` or `/goal clear`. Called regardless of which lane the send actually took
  // (direct /chat, steer, or urgent) — the chip tracks operator intent, not delivery.
  const applyGoalCommand = useCallback((sentText: string) => {
    const parsed = parseGoalCommand(sentText)
    if (!parsed) return
    const key = goalStorageKey(projectId, effectiveChatId || undefined)
    if (parsed.kind === 'clear') {
      try { localStorage.removeItem(key) } catch { /* ignore */ }
      setGoalText(null)
    } else {
      const stored = parsed.text.slice(0, 200) // cap stored length; the chip itself truncates to 60 for display
      try { localStorage.setItem(key, stored) } catch { /* ignore */ }
      setGoalText(stored)
    }
  }, [projectId, effectiveChatId])

  // spec-080: persist planMode toggle (per-chat key)
  const handlePlanModeChange = useCallback((v: boolean) => {
    setPlanMode(v)
    try { localStorage.setItem(planModeStorageKey(projectId, effectiveChatId || undefined), v ? '1' : '0') } catch { /* ignore */ }
  }, [projectId, effectiveChatId])

  // T3: persist autoRotate toggle to localStorage (per-chat key)
  const handleAutoRotateChange = useCallback((v: boolean) => {
    setAutoRotate(v)
    try { localStorage.setItem(autoRotateStorageKey(projectId, effectiveChatId || undefined), v ? '1' : '0') } catch { /* ignore */ }
  }, [projectId, effectiveChatId])

  // T2: auto-grow the composer textarea with content, capped at 6 rows (~150px).
  useEffect(() => {
    const ta = textareaRef.current
    if (!ta) return
    ta.style.height = 'auto'
    ta.style.height = `${Math.min(ta.scrollHeight, 150)}px`
  }, [input])

  useEffect(() => { streamingRef.current = streaming }, [streaming])
  // Android share sheet → this composer. MainActivity forwards the shared text as a
  // cops:intent event; only the ACTIVE tab takes it, so the text lands in the chat the
  // operator is actually looking at rather than in every open project at once.
  useEffect(() => {
    if (!isActive) return
    const onIntent = (e: Event) => {
      const detail = (e as CustomEvent).detail as { kind?: string; value?: string } | undefined
      if (detail?.kind !== 'share' || !detail.value) return
      const shared = detail.value
      setInput(prev => (prev.trim() ? `${prev}\n${shared}` : shared))
    }
    window.addEventListener('cops:intent', onIntent)
    return () => window.removeEventListener('cops:intent', onIntent)
  }, [isActive])

  // Reload gate for useBuildWatch: a self-update must not swallow a turn the operator is
  // watching stream, nor a draft they have not sent. Only the ACTIVE tab writes the flag —
  // every open project mounts a ChatTab, and a hidden one reporting "idle" would clear the
  // gate for the tab actually in front of the operator.
  useEffect(() => {
    if (!isActive) return
    setAppBusy(streaming || run !== null || input.trim().length > 0)
    return () => setAppBusy(false)
  }, [isActive, streaming, run, input])

  const errorRef = useRef('')
  useEffect(() => { errorRef.current = error }, [error])

  // Keep the ref in sync with the state so SSE/bus closures can read the live value.
  useEffect(() => { isCompactingRef.current = isCompacting }, [isCompacting])

  // Cleanup fallback timer on unmount to avoid ghost state after tab switch / unmount.
  useEffect(() => {
    return () => {
      if (compactFallbackTimerRef.current !== null) {
        clearTimeout(compactFallbackTimerRef.current)
        compactFallbackTimerRef.current = null
      }
    }
  }, [])

  // Load pending deferred runs for this project (for the queued chip).
  // Filters client-side by session_key === project.session_key.
  const refreshPendingDeferred = useCallback(async () => {
    if (!project.session_key) return
    try {
      const all = await api.deferredList('?status=pending')
      const sk = project.session_key
      setPendingDeferred((all as Array<Record<string, unknown>>).filter(r => r['session_key'] === sk))
    } catch {
      // Non-fatal — chip just shows stale data
    }
  }, [project.session_key])

  useEffect(() => {
    refreshPendingDeferred()
    const id = setInterval(refreshPendingDeferred, 45_000)
    return () => clearInterval(id)
  }, [refreshPendingDeferred])

  // T1: ref for the tools-menu container so we can close it on outside click.
  const toolsMenuRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!showToolsMenu) return
    function onOut(e: MouseEvent) {
      if (toolsMenuRef.current && !toolsMenuRef.current.contains(e.target as Node)) {
        setShowToolsMenu(false)
      }
    }
    function onKey(e: KeyboardEvent) { if (e.key === 'Escape') setShowToolsMenu(false) }
    document.addEventListener('mousedown', onOut)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onOut)
      document.removeEventListener('keydown', onKey)
    }
  }, [showToolsMenu])

  // T1: extracted defer-after-reset handler — shared by inline button (desktop) and "+" menu (mobile).
  const handleDeferAfterReset = useCallback(async () => {
    if (!input.trim()) return
    setDeferAfterResetBusy(true)
    setShowToolsMenu(false)
    try {
      await api.deferredCreate({ project: project.id, prompt: input, fire_on_reset: true })
      setInput('')
      let toastMsg: string = t['chat.defer_after_reset_toast_plain']
      try {
        const usage = await api.usage()
        // The same window the server waits for — the 5-hour one on Pro/Max, the weekly one on
        // a plan without it — so the toast never names a reset that is not the one that counts.
        const lead = leadPlanWindow(usage.limits, usage.now)
        if (lead?.d.resets_at) {
          const d = new Date(lead.d.resets_at * 1000)
          const hh = String(d.getHours()).padStart(2, '0')
          const mm = String(d.getMinutes()).padStart(2, '0')
          const day = d.toDateString() === new Date().toDateString()
            ? '' : `${d.toLocaleDateString(undefined, { weekday: 'short' })} `
          toastMsg = t['chat.defer_after_reset_toast'].replace('{time}', `${day}${hh}:${mm}`)
        }
      } catch { /* usage unavailable — use plain message */ }
      setDeferToast(toastMsg)
      setTimeout(() => setDeferToast(null), 4000)
      await refreshPendingDeferred()
    } catch (e: unknown) {
      setDeferToast(e instanceof Error ? e.message : String(e))
      setTimeout(() => setDeferToast(null), 4000)
    } finally {
      setDeferAfterResetBusy(false)
    }
  }, [input, project.id, refreshPendingDeferred])

  // spec-051: hydrate a pending rate-limit resume prompt (survives reload before the
  // operator answers). Filters awaiting_confirmation records by this project's session.
  const refreshResumePrompt = useCallback(async () => {
    if (!project.session_key) return
    try {
      const all = await api.deferredList('?status=awaiting_confirmation')
      const sk = project.session_key
      const mine = (all as Array<Record<string, unknown>>).filter(r => r['session_key'] === sk)
      const latest = mine[mine.length - 1]
      if (latest) {
        setResumePrompt({ deferredId: String(latest['id']), resetsAt: '' })
      }
    } catch {
      // Non-fatal — the live bus event still drives the prompt.
    }
  }, [project.session_key])

  useEffect(() => { refreshResumePrompt() }, [refreshResumePrompt])

  // spec-080 (+ spec-082 A): reload-durability for the approval cards — the active chat's
  // plan_id / decision_id pointers (chats.json) survive reloads; re-fetch the record and
  // re-pin the card. One /chats read serves both pointers.
  const refreshPlanPrompt = useCallback(async () => {
    try {
      const data = await api.chats(projectId)
      const chats = (data?.chats || []) as unknown as Array<Record<string, unknown>>
      const activeId = effectiveChatId || (data?.active as string | undefined)
      const mine = chats.find(c => c['id'] === activeId)
      const decisionId = mine ? (mine['decision_id'] as string | undefined) : undefined
      if (!decisionId) {
        setToolPrompt(null)
      } else {
        api.decisionGet(projectId, decisionId).then(rec => {
          setToolPrompt(rec && rec.status === 'awaiting_approval'
            ? { decisionId, chatId: (rec.chat_id as string | null) ?? null,
                toolName: String(rec.tool_name || 'Tool'),
                preview: String(rec.tool_preview || '') }
            : null)
        }).catch(() => { /* live bus event still drives the card */ })
      }
      const planId = mine ? (mine['plan_id'] as string | undefined) : undefined
      if (!planId) { setPlanPrompt(null); return }
      const rec = await api.planGet(projectId, planId)
      if (rec && rec.status === 'awaiting_approval') {
        setPlanPrompt({ planId, chatId: (rec.chat_id as string | null) ?? null,
                        planText: String(rec.plan_text || ''),
                        planFilePath: (rec.plan_file_path as string | null) ?? null })
      } else {
        setPlanPrompt(null)
      }
    } catch {
      // Non-fatal — the live bus event still drives the card.
    }
  }, [projectId, effectiveChatId])

  useEffect(() => { refreshPlanPrompt() }, [refreshPlanPrompt])

  // Record a freshly hydrated history window: its session and first position, and drop the
  // scroll-back pages that no longer sit directly above it.
  const adoptHistoryWindow = useCallback((res: SessionHistoryResponse) => {
    const sid = historyId(res)
    historyProviderRef.current = res.provider ?? 'claude'
    setForgetFromMs(typeof res.forget_from_ms === 'number' ? res.forget_from_ms : null)
    // An empty window starts at the session's first message.
    const first = res.messages.length ? res.messages[0].idx : 0
    const start = typeof first === 'number' ? first : null
    if (start === 0) prevOfRef.current.set(sid ?? '', res.prev_session ?? null)
    const continued = continuesAfterReset(olderRef.current, historySessionRef.current, res.prev_session)
    const same = (sid != null && sid === historySessionRef.current) || continued
    historySessionRef.current = sid
    windowStartRef.current = start
    const kept = olderAfterHydrate(olderRef.current, start, same)
    if (continued && kept.length && res.prev_session) {
      // The operator may have switched providers between the reset and the first turn.
      setOlder([...kept.slice(0, -1), breakRow(sid, res.prev_session)])
    } else if (kept !== olderRef.current) setOlder(kept)
  }, [setOlder])

  // Fetch what sits above everything shown and prepend it: the next page of the topmost session,
  // or — past a session's first message — the session it continued from, under a reset marker.
  const loadOlder = useCallback(() => {
    if (loadingOlderRef.current) return
    const step = nextOlder(olderRef.current, historySessionRef.current, windowStartRef.current, prevOf)
    if (!step) return
    const sid = step.kind === 'page' ? step.sid : step.prev.session_id
    const provider = step.kind === 'prev' ? step.prev.provider ?? 'claude'
      : olderRef.current[0]?.sessionProvider ?? historyProviderRef.current
    const windowSid = historySessionRef.current
    const topBefore = olderRef.current[0]?.id
    loadingOlderRef.current = true
    setLoadingOlder(true)
    const req = step.kind === 'prev' && !step.prev.available
      ? Promise.resolve(null)
      : api.sessionHistory(projectId, isAdapterProvider(provider) ? undefined : sid, undefined, { provider, id: sid },
        step.kind === 'page' ? { before: step.before, limit: OLDER_PAGE } : { limit: OLDER_PAGE })
    req
      .catch(err => {
        // A missing adapter thread is only discovered when its reader opens it. Stop at
        // the divider so the short-feed effect cannot repeatedly request a missing thread.
        if (step.kind === 'prev' && isAdapterProvider(provider) && [400, 502].includes(err?.status)) return null
        throw err
      })
      .then(res => {
        // A hydrate may have switched the session or replaced the pages while this was in flight.
        if (historySessionRef.current !== windowSid || olderRef.current[0]?.id !== topBefore) return
        if (res && (historyId(res) !== sid || (res.provider ?? 'claude') !== provider)) return
        if (res && (!res.messages.length || res.messages[0].idx === 0)) {
          prevOfRef.current.set(sid, res.prev_session ?? null)
        }
        const page = res ? histToMessages(res.messages, sid !== windowSid ? sid : undefined)
          .map(row => ({ ...row, sid, sessionProvider: provider })) : []
        const rows = step.kind === 'prev'
          ? [...page, breakRow(step.from, res ? step.prev : { ...step.prev, available: false })] : page
        if (!rows.length) return
        const feed = feedRef.current
        olderAnchorRef.current = feed ? { height: feed.scrollHeight, top: feed.scrollTop } : null
        setOlder([...rows, ...olderRef.current])
      })
      .catch(() => { /* the next scroll near the top retries */ })
      .finally(() => {
        loadingOlderRef.current = false
        setLoadingOlder(false)
      })
  }, [projectId, setOlder, prevOf])

  // Keep the viewport on the same message when a page lands above it.
  useLayoutEffect(() => {
    const anchor = olderAnchorRef.current
    const feed = feedRef.current
    if (!anchor || !feed) return
    olderAnchorRef.current = null
    feed.scrollTop = anchor.top + (feed.scrollHeight - anchor.height)
  }, [olderMsgs])

  // A feed too short to scroll never fires the scroll that loads what is above it — the usual
  // case right after a context reset, when the new session holds a message or two. Fill it.
  // A hidden tab has no height and is left alone.
  useEffect(() => {
    const feed = feedRef.current
    if (!feed || feed.clientHeight === 0 || loadingOlder) return
    if (feed.scrollHeight <= feed.clientHeight + 8) loadOlder()
  }, [olderMsgs, messages, loadingOlder, loadOlder])

  // Stick-to-bottom: auto-scroll only when the user is pinned (within SCROLL_PIN_THRESHOLD of bottom).
  // When unpinned (user scrolled up), new content does NOT jump the viewport — instead the pill
  // appears. The user clicking the pill re-pins and scrolls to bottom.

  // Scrolls the feed to the bottom and re-pins. Call on intentional actions (send, initial load).
  const scrollToBottom = useCallback(() => {
    const feed = feedRef.current
    if (!feed) return
    feed.scrollTop = feed.scrollHeight
    pinnedRef.current = true
    setShowNewMsgPill(false)
  }, [])

  // onScroll: update pinned state based on how close the user is to the bottom.
  const handleFeedScroll = useCallback(() => {
    const feed = feedRef.current
    if (!feed) return
    const distFromBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight
    const nowPinned = distFromBottom <= SCROLL_PIN_THRESHOLD
    pinnedRef.current = nowPinned
    if (nowPinned) setShowNewMsgPill(false)
    if (feed.scrollTop < OLDER_TRIGGER_PX) loadOlder()
  }, [loadOlder])

  useEffect(() => {
    if (pinnedRef.current) {
      // User is pinned to bottom — auto-follow new content.
      bottomRef.current?.scrollIntoView({ behavior: 'auto', block: 'end' })
    } else {
      // User has scrolled up — show the pill so they know new content arrived.
      setShowNewMsgPill(true)
    }
  }, [messages])

  // D-05: Adjust chat-wrap height when the virtual keyboard appears on mobile.
  // Phase H (Chrome compression fix): use vv.height relative to vv itself, not
  // window.innerHeight. In standalone/installed PWA mode, window.innerHeight equals
  // the full screen height while vv.height already accounts for the keyboard.
  // We only shrink when the keyboard is unambiguously open (vv.height dropped by
  // more than 150px vs. the baseline captured at mount) to avoid false triggers
  // from address-bar show/hide in regular browser mode.
  useEffect(() => {
    if (!isTouchDevice) return
    const vv = window.visualViewport
    if (!vv) return
    // Baseline: the full available height at mount (before any keyboard)
    const baselineHeight = vv.height
    function onViewportResize() {
      const chatWrap = textareaRef.current?.closest('.chat-wrap') as HTMLElement | null
      if (!chatWrap) return
      const reduction = baselineHeight - vv!.height
      // Only shrink when the keyboard is clearly open (>150px reduction)
      chatWrap.style.height = reduction > 150
        ? `${vv!.height}px`
        : ''
    }
    vv.addEventListener('resize', onViewportResize)
    return () => vv.removeEventListener('resize', onViewportResize)
  }, [])

  // Track the narrow-viewport breakpoint (must match the 768px CSS breakpoint) so the
  // context/model/think cluster renders in the composer bar on mobile, top bar on desktop.
  useEffect(() => {
    const mq = window.matchMedia('(max-width: 768px)')
    const onChange = () => setIsMobile(mq.matches)
    onChange()
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])

  // Tick timers removed from ChatTab — now owned by RunStatusBar and CacheCountdownBadge
  // child components. This prevents the message list from re-rendering every second.

  function histToMessages(items: HistoryMessage[], otherSession?: string): ChatMessage[] {
    const out: ChatMessage[] = []
    const prefix = otherSession ? `hist-${otherSession.slice(0, 12)}-` : 'hist-'
    items.forEach((m, i) => {
      const msg: ChatMessage = {
        // The feed position keeps an id stable across hydrates and unique across pages; rows of an
        // earlier session (scrolled back past a reset) carry its id so positions cannot collide.
        id: `${prefix}${m.idx ?? i}`, role: m.role, text: m.text, tools: m.tools, streaming: false,
        ...(m.idx != null ? { idx: m.idx } : {}),
        ...(m.uuid ? { uuid: m.uuid } : {}),
        ...(m.ts != null ? { ts: m.ts } : {}),
        ...(m.note ? { note: true } : {}),
      }
      // The transcript logs one line per raw model turn, so a no-narration tool chain
      // (call → result → call, with no text in between) becomes several adjacent
      // assistant lines here. Live streaming already folds those into one bubble
      // (appendChunk keeps appending to the open bubble while its text is empty) —
      // mirror that same rule here so a reload doesn't fragment the identical chain
      // into several single-tool bubbles the tool-group spoiler can't collapse.
      // Requiring the previous bubble to already carry a tool (not just text) keeps
      // this from swallowing an unrelated tool call that follows a narrated remark.
      const prev = out[out.length - 1]
      if (prev && prev.role === 'assistant' && msg.role === 'assistant' &&
          msg.text === '' && msg.tools.length > 0 && prev.tools.length > 0) {
        prev.tools = [...prev.tools, ...msg.tools]
        return
      }
      out.push(msg)
    })
    return out
  }

  // Fetch /live + history and rebuild the in-flight turn (or restore the final answer).
  // Callers supply isCancelled() so each call site manages its own cancellation token.
  // This is intentionally a one-shot fetch — no persistent connection added.
  const hydrateFromServer = useCallback((isCancelled: () => boolean) => {
    // Pass the active chat's session_id so we always read from the correct transcript,
    // even when ctx["sessions"] lags (e.g. right after a service restart). The ref is
    // always fresh at call time — no stale closure risk.
    const sessionId = activeSessionIdRef.current ?? undefined
    // With scroll-back pages loaded, ask for everything after them so the window cannot slide
    // away and leave a gap (lib/historyPaging).
    const since = sinceFor(olderRef.current)
    return Promise.all([
      api.sessionHistory(projectId, sessionId, undefined, undefined, since != null ? { since } : undefined),
      api.chatQueue(projectId).catch(() => ({ items: [] as Array<{ id: string; text: string; created_at: number }> })),
      // Spec-035 L3: /live replaces /running — returns running state + turn history + started_at
      api.projectLive(projectId).catch(() => ({ running: false, turn_id: null, started_at: null, model: null, cost_usd: null, prompt: '', cursor: -1, events: [] as Array<Record<string, unknown>>, board_events: [], pending_handoff: null as string | null, chat_id: null as string | null })),
    ]).then(([histRes, queueRes, liveRes]) => {
      // Guard the ASYNC apply: if this client began POST-streaming a turn while the fetch was in
      // flight, the POST stream is the authority. Applying a stale history/live snapshot now would
      // replace the optimistic user+assistant bubbles and re-order the canvas — the just-sent
      // message jumps ABOVE the previous answer. streamingRef is a live ref (not the closed-over
      // value), so this reflects the state at apply time, closing the race. (message-order bug)
      if (isCancelled() || streamingRef.current) return
      adoptHistoryWindow(histRes)
      setQueueItems(queueRes.items)
      setContextTokens(histRes.context_tokens != null ? histRes.context_tokens : null)
      if (histRes.context_window != null && histRes.context_window > 0) setContextWindow(histRes.context_window)
      if (histRes.context_warn_at != null && histRes.context_warn_at > 0) setContextWarnAt(histRes.context_warn_at)
      if (histRes.context_warn_red != null && histRes.context_warn_red > 0) setContextWarnRed(histRes.context_warn_red)
      if (histRes.context_rotate_at != null && histRes.context_rotate_at > 0) setContextRotateAt(histRes.context_rotate_at)
      // Spec-033: seed cache freshness anchor from the persisted transcript data
      if (histRes.last_turn_at != null) setLastTurnEndMs(histRes.last_turn_at)
      if (histRes.last_cache_hit_pct != null) setLastCacheHitPct(histRes.last_cache_hit_pct)

      setPendingHandoff(liveRes.pending_handoff ?? null)

      // spec-052 Phase 7: re-inject recent board strips so they survive reload / tab
      // switch / mid-stream. Reset the live-dedup set to exactly these keys — a later
      // SSE delivery of the same event is then deduped, and a re-hydration rebuilds
      // identically (idempotent; strips dismissed this session that aged out won't return).
      const boardRows = (liveRes.board_events ?? []).map(boardEventToMsg)
      seenBoardEventKeysRef.current = new Set((liveRes.board_events ?? []).map(boardEventKey))

      // The SDK flushes the in-flight user turn to the transcript at run start, so a
      // mid-run hydrate (page reload, project re-activation, or a mobile orientation
      // flip that remounts ChatTab across the 768px narrow/split boundary) finds the
      // prompt ALREADY in session history. Injecting makeUserMsg(prompt) on top then
      // double-renders the user bubble. Suppress the injected bubble when history
      // already ends with this exact prompt; still inject it otherwise (e.g. a queued
      // send the SDK hasn't flushed, or a missed run_start). Compared trimmed — history
      // strips SDK service blocks.
      const histMsgs = histToMessages(histRes.messages)
      const livePrompt = (liveRes.prompt || '').trim()
      const promptInHistory =
        livePrompt.length > 0 &&
        histMsgs.length > 0 &&
        histMsgs[histMsgs.length - 1].role === 'user' &&
        histMsgs[histMsgs.length - 1].text.trim() === livePrompt
      const matchingUserIndex = livePrompt
        ? histMsgs.findLastIndex(m => m.role === 'user' && m.text.trim() === livePrompt)
        : -1
      const liveAnswerInHistory = matchingUserIndex >= 0 &&
        histMsgs.slice(matchingUserIndex + 1).some(m => m.role === 'assistant' && !m.streaming)

      // Multichat isolation: if the live buffer belongs to a different chat in this
      // project, don't adopt it — treat it as "not running for us". When chat_id is
      // absent (old server, card/TG run) fall through to normal logic (no regression).
      const liveIsOurs = !liveRes.chat_id || !effectiveChatId || liveRes.chat_id === effectiveChatId
      if (liveIsOurs && liveRes.running && liveAnswerInHistory) {
        hydratedCompletedTurnRef.current = true
        setMessages([...histMsgs, ...boardRows])
        setRun(null)
        seedCursor(liveRes.cursor)
        lastAppliedSeqRef.current = Math.max(lastAppliedSeqRef.current, liveRes.cursor)
      } else if (liveIsOurs && liveRes.running && liveRes.events.length > 0) {
        // ── Spec-035 L4: hydrate transcript from live buffer ──────────────────
        // Replay buffered events on top of session history to reconstruct the
        // in-flight turn. History is appended first; then the live events play.
        // Open a streaming assistant message for the ongoing turn. Use the turn's
        // real prompt (queue-visibility fix) so a missed run_start doesn't leave a
        // '…' placeholder; fall back to '…' only when the server didn't carry it.
        const liveAssistantMsg = makeAssistantMsg()
        let liveMsgs: ChatMessage[] = promptInHistory
          ? [...histMsgs, liveAssistantMsg]
          : [...histMsgs, makeUserMsg(liveRes.prompt || '…'), liveAssistantMsg]
        // spec-086: session-history already carries a steered message (queued_command
        // attachment), so the buffer replay below must not render it a second time.
        const histUserTexts = new Set(
          histMsgs.filter(m => m.role === 'user').map(m => m.text.trim()))
        const liveSubagents: SubagentEntry[] = []
        for (const ev of liveRes.events) {
          const etype = ev['type'] as string | undefined
          if (etype === 'text') {
            liveMsgs = ev['note']
              ? appendNote(liveMsgs, ev['text'] as string ?? '')
              : reconcileFinalText(liveMsgs, ev['text'] as string ?? '')
          } else if (etype === 'text_delta') {
            liveMsgs = appendDelta(liveMsgs, ev['text'] as string ?? '')
          } else if (etype === 'tool') {
            const { type: _t, seq: _s, ...toolFields } = ev
            liveMsgs = appendChunk(liveMsgs, { kind: 'tool', tool: toolFields as unknown as ChatToolCall })
          } else if (etype === 'subagent') {
            const sEvt = toSubagentEvent(ev)
            if (sEvt) {
              const updated = applySubagentEvent(liveSubagents, sEvt)
              liveSubagents.length = 0
              liveSubagents.push(...updated)
            }
          } else if (etype === 'peer_message') {
            const who = (ev['sender'] as string) || 'another session'
            const body = (ev['text'] as string) || ''
            if (body) liveMsgs = [...finalizeStreaming(liveMsgs), makeUserMsg(`↔ ${who} · ${body}`)]
          } else if (ev['kind'] === 'steer') {
            // spec-086: an operator message injected into THIS turn. The replay loop
            // discriminated on `type` only, so the bubble the live bus had rendered
            // disappeared on every hydrate (5 s poll, tab switch, reload) — the operator
            // saw their own message flash and vanish. Skip when history already carries it.
            const steerText = ((ev['text'] as string) ?? '').trim()
            if (steerText && !histUserTexts.has(steerText)) {
              liveMsgs = [...finalizeStreaming(liveMsgs), makeUserMsg(steerText)]
            }
          }
          // result/error/done would only appear if the turn already finished —
          // server sets running=true only for ongoing turns, so these are absent.
        }
        setMessages([...liveMsgs, ...boardRows])
        setSubagents([...liveSubagents])
        // Spec-035: server-authoritative timer — convert epoch seconds to ms
        const startMs = liveRes.started_at != null ? liveRes.started_at * 1000 : Date.now()
        setServerStartedAt(startMs)
        busActiveRef.current = true
        const now = Date.now()
        setRun({ startedAt: startMs, lastEventAt: now, currentTool: null, source: 'card' })
        // Seed the SSE cursor so the activity-stream subscription starts from where
        // the snapshot left off — no gap, no duplicates.
        seedCursor(liveRes.cursor)
        lastAppliedSeqRef.current = Math.max(lastAppliedSeqRef.current, liveRes.cursor)
      } else if (liveIsOurs && liveRes.running) {
        // Running but no buffered events yet (turn just started). Still show the
        // user bubble + an open assistant message (queue-visibility fix) — a queued
        // message draining here would otherwise show NO user message at all.
        const startMs = liveRes.started_at != null ? liveRes.started_at * 1000 : Date.now()
        // Open an assistant message so a draining queued message renders its output.
        // User bubble: from history if already flushed, else inject (see promptInHistory).
        setMessages(promptInHistory
          ? [...histMsgs, makeAssistantMsg(), ...boardRows]
          : liveRes.prompt
            ? [...histMsgs, makeUserMsg(liveRes.prompt), makeAssistantMsg(), ...boardRows]
            : [...histMsgs, ...boardRows])
        setServerStartedAt(startMs)
        busActiveRef.current = true
        setRun({ startedAt: startMs, lastEventAt: Date.now(), currentTool: null, source: 'card' })
        seedCursor(liveRes.cursor)
        lastAppliedSeqRef.current = Math.max(lastAppliedSeqRef.current, liveRes.cursor)
      } else {
        // A turn that ENDED IN AN ERROR is in no provider's history: the error never is, and a chat
        // whose first turn failed has no session at all (a Grok chat right after a switch), so its
        // prompt is missing too. The server keeps the finished turn's buffer for a few minutes —
        // rebuild that exchange from it, or every re-hydrate (the post-turn reconcile, a tab switch,
        // a reload) blanks the message and the error out.
        const failed = liveRes.chat_id && liveRes.chat_id === effectiveChatId && !liveAnswerInHistory
          ? [...liveRes.events].reverse().find(e => e['type'] === 'error')
          : undefined
        const failedTail: ChatMessage[] = failed
          ? [
              ...(matchingUserIndex < 0 && livePrompt ? [makeUserMsg(liveRes.prompt ?? livePrompt)] : []),
              {
                ...makeAssistantMsg(), streaming: false,
                error: String(failed['error'] || 'unknown error')
                  + (failed['terminal_reason'] ? ` (${String(failed['terminal_reason'])})` : ''),
              },
            ]
          : []
        setMessages([...histMsgs, ...failedTail, ...boardRows])
        // Idle snapshot: future live events must still dedup against the replayed cursor.
        lastAppliedSeqRef.current = Math.max(lastAppliedSeqRef.current, liveRes.cursor || 0)
      }
      // Clear any stale error banner left over from a prior aborted stream so
      // the operator sees the recovered content, not an old error.
      setError('')
    }).catch(() => {
      // A failed read of history must not erase what is on screen. This runs as the post-turn
      // reconcile too, where the canvas holds the live-streamed reply: wiping it on a 4xx/5xx
      // (a provider whose history reader is down, a transient network error) made a finished
      // answer vanish the moment the turn ended. A chat switch / reset already cleared the
      // canvas before it hydrates, so keeping it is the same as the old reset there.
      if (!isCancelled()) setError('')
    })
  }, [projectId, effectiveChatId, seedCursor, adoptHistoryWindow])

  // spec-098 P4: the chat's turns were cut from the transcript. Drop every row that came from
  // the old window (scroll-back pages, live rows of the forgotten range) and read the history
  // again - the hydrate replaces the feed with exactly what is still on disk.
  const refetchAfterForget = useCallback(() => {
    setOlder([])
    historySessionRef.current = null
    windowStartRef.current = null
    hydrateFromServer(() => false)
  }, [setOlder, hydrateFromServer])

  // spec-071: verify-then-hydrate after a live-rendered turn completes. The completion hydrate
  // was removed (72043ee) to stop flicker, but dropped bus events / broken replay could leave
  // the canvas missing the final text with NO recovery path. Debounce, then re-check /live:
  // if a follow-on turn started (auto-continue), skip — its own lifecycle reconciles; if the
  // session is genuinely idle, hydrate canonical history once (idempotent when nothing was missed).
  const scheduleCompletionReconcile = useCallback(() => {
    window.setTimeout(() => {
      if (streamingRef.current || busActiveRef.current) return
      api.projectLive(projectId)
        .then(res => {
          if (res.running || streamingRef.current || busActiveRef.current) return
          hydrateFromServer(() => streamingRef.current || busActiveRef.current)
        })
        .catch(() => {/* non-critical */})
    }, 1200)

  }, [projectId, hydrateFromServer])

  useEffect(() => {
    let cancelled = false
    setHydratedChatId(null)
    abortRef.current?.abort()
    // The abort's finally runs a microtask later, so streamingRef would still read true when
    // hydrateFromServer checks it at the bottom of this effect — and the freshly opened chat
    // would stay blank until the next event. Drop it here, synchronously.
    streamingRef.current = false
    clearFeed()
    // hist-N ids restart at 0 per chat, so a stale expanded id could otherwise match
    // an unrelated bubble in the next chat — clear alongside the message list.
    setExpandedToolGroups(new Set())
    // Restore any saved draft for this project+chat; fall back to empty string.
    // Text TYPED while the chat list was still loading (no chat id yet) belongs to the chat the
    // list resolves to: restoring that chat's draft over it erased it — '' for a chat without
    // one — and Send stayed greyed out (tests/e2e/test_composer_early_typing.py). Only typed
    // text is carried: the per-project fallback restored at mount may be text an earlier
    // visit lost this same way, and it must not overwrite the chat's own draft. Once the chat
    // is known the fallback key has no reader left, so it is dropped.
    const resolvingChat = draftChatIdRef.current === '' && !!effectiveChatId
    const typedBeforeChatKnown = resolvingChat && input !== fallbackDraftRef.current ? input : ''
    draftChatIdRef.current = effectiveChatId
    try {
      const savedDraft = localStorage.getItem(draftStorageKey(projectId, effectiveChatId || undefined)) ?? ''
      if (!effectiveChatId) fallbackDraftRef.current = savedDraft
      setInput(typedBeforeChatKnown || savedDraft)
      if (resolvingChat) localStorage.removeItem(draftStorageKey(projectId))
    } catch {
      setInput(typedBeforeChatKnown)
    }
    setStreaming(false)
    setError('')
    setRun(null)
    setServerStartedAt(null)
    setSubagents([])
    seenSubagentKeysRef.current = new Set()
    seenBoardEventKeysRef.current = new Set()
    setQueueItems([])
    setQueueEditId(null)
    setQueueEditText('')
    busActiveRef.current = false
    hydratedCompletedTurnRef.current = false
    lastAppliedSeqRef.current = -1
    setContextTokens(null)
    setPrevContextTokens(null)
    setAttachments([])
    setContextWarnFromBackend(false)
    setWarnDismissedAtTokens(null)
    setLastTurnEndMs(null)
    setLastCacheHitPct(null)
    setLastFreshTokens(null)
    // Re-pin on project/chat switch so initial load lands at the bottom.
    pinnedRef.current = true
    setShowNewMsgPill(false)

    void hydrateFromServer(() => cancelled)
      .finally(() => { if (!cancelled) setHydratedChatId(effectiveChatId) })

    return () => { cancelled = true }
  // Spec-037: re-hydrate when the active chat changes (activeChatId drives all chat state)
  }, [projectId, effectiveChatId, seedCursor]) // eslint-disable-line react-hooks/exhaustive-deps -- hydration callback is intentionally stable through refs

  // Persist the chat input draft to localStorage on every change so a stream abort,
  // projects refresh, or accidental tab close doesn't wipe unsent text.
  // Cleared on successful send (see sendMessage below).
  //
  // ⚠️ Must run AFTER the mount/chat-switch effect above (source order = effect-fire order
  // within one commit). A remount (e.g. portrait<->landscape crossing the mobile-narrow
  // breakpoint swaps ProjectView's render branch, see [[orientation-flip-remounts-chattab]])
  // starts `input` at '' again; if this effect fired FIRST it would see that stale '' and
  // wipe the just-saved draft from localStorage before the restore effect above got a chance
  // to read it back into state.
  useEffect(() => {
    try {
      const key = draftStorageKey(projectId, effectiveChatId || undefined)
      if (input) {
        localStorage.setItem(key, input)
      } else {
        localStorage.removeItem(key)
      }
    } catch { /* localStorage unavailable */ }
  }, [input, projectId, effectiveChatId])

  // spec-052 Phase 4a: consume a "Discuss this card" request from the board — seed the composer.
  useEffect(() => {
    if (!discussCard) return
    setInput(prev => prev.trim() ? prev : `About card "${discussCard.title}" (${discussCard.cardId}): `)
    onDiscussConsumed?.()
  }, [discussCard]) // eslint-disable-line react-hooks/exhaustive-deps

  // Re-hydrate on tab reactivation (false→true transition).
  // Fixes missed SSE events while the tab was inactive: fetches /live + history and
  // rebuilds the in-flight turn (or restores the final answer) without a page refresh.
  // Guard: skip if a direct /chat stream is already rendering (streamingRef.current).
  // No setMessages([]) before fetch — swap after resolve to avoid a blank flash.
  useEffect(() => {
    const wasActive = prevIsActiveRef.current
    prevIsActiveRef.current = isActive ?? false

    // Only act on false→true transitions; skip initial mount (mount effect already hydrates).
    if (!isActive || wasActive) return
    // Direct /chat stream is rendering live — don't clobber it.
    if (streamingRef.current) return

    let cancelled = false
    hydrateFromServer(() => cancelled)
    return () => { cancelled = true }
  }, [isActive, hydrateFromServer])

  // Mobile resume: clear stale error banner + re-hydrate when screen turns back on.
  // The existing reactivation effect only fires on false→true isActive transitions, so
  // if the chat tab was already active when the screen went off, the banner persists.
  // This effect catches visibilitychange→visible and the network "online" event while
  // the tab is active, and re-hydrates as long as no live stream is in progress.
  useEffect(() => {
    if (!isActive) return

    const onResume = () => {
      if (document.visibilityState !== 'visible') return
      // Don't clobber an actively rendering /chat stream; but if an error banner is
      // showing the stream is frozen — still recover so the banner gets cleared.
      if (streamingRef.current && !errorRef.current) return
      let cancelled = false
      hydrateFromServer(() => cancelled)
      // Cancellation cleanup runs on the next resume event or unmount.
      return () => { cancelled = true }
    }

    document.addEventListener('visibilitychange', onResume)
    window.addEventListener('online', onResume)
    return () => {
      document.removeEventListener('visibilitychange', onResume)
      window.removeEventListener('online', onResume)
    }

  }, [isActive, hydrateFromServer])

  // Periodic poll of /live while tab is active (restores indicator after bus miss).
  // Spec-035: uses /live (not /running) so we get started_at for the server-authoritative timer.
  useEffect(() => {
    if (!isActive) return
    let cancelled = false

    async function sync() {
      if (cancelled || streamingRef.current) return
      try {
        const res = await api.projectLive(projectId)
        if (cancelled) return
        // Multichat: only react to a run that belongs to THIS chat tab. A peer chat in the
        // same project shares the project-level running lock, so /live reports running=true
        // for the peer's run too — without this guard we'd flip busActiveRef on for a foreign
        // run (no SSE stream attached), then finalize/clobber our own messages when it ends.
        // chat_id absent (card/TG/old server) → treat as ours (no single-chat regression).
        const liveIsOurs = !res.chat_id || !effectiveChatId || res.chat_id === effectiveChatId
        if (res.running && liveIsOurs) {
          wasServerRunningRef.current = true
          // The run indicator (and with it the Stop button) tracks the SERVER, not our
          // local "am I rendering this turn" flag. Restoring it INSIDE the !busActiveRef
          // branch was a hole: several paths null `run` without clearing busActiveRef
          // (the {type:"queued"} ack, sendMessage's finally), and while busActiveRef sat
          // stale-true the poll refused to bring `run` back — the composer stayed on
          // "Send" with no Stop for the rest of a run that was very much alive.
          // Spec-035: use server started_at to avoid re-stamping the timer on each poll.
          const startMs = res.started_at != null ? res.started_at * 1000 : Date.now()
          setServerStartedAt(prev => prev ?? startMs)
          setRun(r => r ?? { startedAt: startMs, lastEventAt: Date.now(), currentTool: null, source: 'card' })
          busActiveRef.current = true
          // Stream-death repair. This poll deliberately restores only the INDICATOR while a
          // run is live — the activity stream is the render source, and hydrating over it
          // would re-order the canvas. But when the stream dies silently (half-open socket
          // after a network switch or a sleeping phone), that left the operator staring at a
          // live Stop button with an empty, frozen chat until they reloaded the page. The
          // stream now reconnects itself after 40 s of silence; this is the backstop for when
          // even that fails (proxy blackholes the retry, offline window): past
          // BUS_SILENCE_REPAIR_MS with no bus event at all, replay /live onto the canvas.
          // Re-stamping the ref bounds it to one repair per silent window, not one per poll.
          if (Date.now() - lastBusEventAtRef.current > BUS_SILENCE_REPAIR_MS) {
            lastBusEventAtRef.current = Date.now()
            hydrateFromServer(() => cancelled)
          }
        } else {
          // Symmetrically: the server says no run of ours is in flight, so the indicator
          // goes away even if busActiveRef was already false (e.g. an optimistic `run`
          // from a send that the backend then parked in the queue). Safe against our own
          // in-flight turn: sync() bails out above while streamingRef is true, and
          // sendMessage sets that ref synchronously before it POSTs.
          setRun(null)
          setServerStartedAt(null)
          if (busActiveRef.current) {
            busActiveRef.current = false
            setSubagents([])
            seenSubagentKeysRef.current = new Set()
            // We rendered this turn live — finalize the open bubble. No SYNCHRONOUS hydrate
            // here (it would race a follow-on turn's live events and flicker); the debounced
            // reconcile below re-checks /live and hydrates only if the session stayed idle —
            // catching turns whose content events were partially dropped. (spec-071)
            setMessages(prev => finalizeStreaming(prev))
            scheduleCompletionReconcile()
            // Spec-041 A2: drain queued message on poll-detected turn completion.
            drainQueue()
          } else if (wasServerRunningRef.current) {
            // A server turn ran that we never adopted (busActiveRef stayed false — missed
            // run_start / auto-continue) and just finished. Without this its answer only
            // appears on the next user action ("message shows up the moment I type").
            // Pull it in now. (card 3f7ada)
            hydrateFromServer(() => cancelled)
          }
          wasServerRunningRef.current = false
        }
      } catch { /* non-critical */ }
    }

    sync()
    const id = setInterval(sync, 5000)
    return () => { cancelled = true; clearInterval(id) }
  }, [isActive, projectId, effectiveChatId]) // eslint-disable-line react-hooks/exhaustive-deps

  // Subscribe to project activity bus (card/TG runs)
  useProjectActivity(evt => {
    // Liveness stamp for the stream-death repair in the /live poll. Stamped before every
    // filter below, so even an event this tab discards still proves the stream is alive.
    lastBusEventAtRef.current = Date.now()
    // Multichat isolation: if the event carries a chat_id and it does not match this
    // tab's active chat, discard it. board_event is project-scoped and must pass through.
    // monitor events are also project-scoped. Events without chat_id (card/TG runs, old
    // server versions) are kept as before — no regression on single-chat projects.
    const evtChatId = (evt as unknown as Record<string, unknown>).chat_id as string | undefined
    if (evtChatId && effectiveChatId && evtChatId !== effectiveChatId && evt.kind !== 'board_event' && evt.kind !== 'monitor') {
      // Foreign chat of THIS project: the canvas ignores it, but its tab should say so —
      // a pulsing dot while the turn runs, a steady one once the answer is waiting.
      if (evt.kind === 'run_start') {
        setChatActivity(prev => ({ ...prev, [evtChatId]: 'running' }))
      } else if (evt.kind === 'run_end') {
        setChatActivity(prev => ({ ...prev, [evtChatId]: 'ready' }))
      }
      return
    }

    // spec-063 Stage 2a: the activity stream is the SINGLE render source for every turn —
    // own sends included (the direct POST body now carries only control frames: queued ack,
    // error, result metadata). The only dedup needed is seq-based: hydrate replay seeds
    // lastAppliedSeqRef, and anything at or below it is already on the canvas. Events
    // without seq (run lifecycle, board, monitor) pass through — they are idempotent or
    // carry their own dedup.
    const evtSeq = (evt as unknown as Record<string, unknown>).seq
    if (typeof evtSeq === 'number') {
      if (evtSeq <= lastAppliedSeqRef.current) return
      lastAppliedSeqRef.current = evtSeq
    }

    const now = Date.now()

    // Seq-tagged engine events: the shared content vocabulary for all run types (direct chat,
    // queued/auto-continue, background runs; cards/deferred still mix in kind-keyed text/tool —
    // handled below — until Stage 2b unifies the vocabulary). Discriminate by `type` FIRST.
    // ⚠️ A tool content event carries BOTH {type:"tool"} AND a tool-type {kind:"bash"|"read"|…}
    // (spread from _format_tool server-side). Gating this branch on `!evt.kind` alone made every
    // live tool event fall through here (its kind isn't 'tool'/'run_start'/…) and get silently
    // dropped — so the tool never split the streaming bubble, the next text block's deltas piled
    // into the SAME bubble, and its {type:"text"} finalize REPLACED the whole bubble (dropping the
    // previous block). That is the "sentence appears then vanishes; Ctrl+R restores it" bug: the
    // transcript (read on reload) keeps every block, the live canvas lost them. Routing by `type`
    // fixes it — lifecycle/card events (run_start/run_end/board_event, card kind:text/kind:tool)
    // have a `kind` and NO `type`, so they still reach the kind branches unchanged.
    const rec = evt as unknown as { type?: string; text?: string; error?: string; [k: string]: unknown }
    if (rec.type || !evt.kind) {
      if (hydratedCompletedTurnRef.current && rec.type !== 'error') return
      if (rec.type === 'text_delta') {
        setRun(r => r ? { ...r, lastEventAt: now, currentTool: null } : r)
        setMessages(prev => appendDelta(prev, rec.text ?? ''))
      } else if (rec.type === 'text') {
        setRun(r => r ? { ...r, lastEventAt: now, currentTool: null } : r)
        setMessages(prev => rec.note ? appendNote(prev, rec.text ?? '') : reconcileFinalText(prev, rec.text ?? ''))
      } else if (rec.type === 'tool') {
        const { type: _t, seq: _s, ...toolFields } = rec
        const tool = toolFields as unknown as ChatToolCall
        setRun(r => r ? { ...r, lastEventAt: now, currentTool: tool } : r)
        setMessages(prev => appendChunk(prev, { kind: 'tool', tool }))
      } else if (rec.type === 'subagent') {
        // Sub-agent lane now feeds from the bus (the direct stream no longer renders).
        const sEvt = toSubagentEvent(rec as Record<string, unknown>)
        if (sEvt) setSubagents(prev => applySubagentEvent(prev, sEvt))
      } else if (rec.type === 'result') {
        // Metrics finalize the open bubble; kind:run_end handles the rest of the
        // lifecycle (run bar reset, queue drain, completion reconcile).
        setMessages(prev => finalizeStreamingWithMetrics(prev, rec as unknown as ChatEventResult, now))
      } else if (rec.type === 'error') {
        // The CLI's own verdict, when it has one, beats a bare stringified exception.
        const er = rec as unknown as { error?: string; terminal_reason?: string | null }
        const detail = er.terminal_reason ? ` (${er.terminal_reason})` : ''
        setMessages(prev => finalizeStreaming(prev, (er.error || 'unknown error') + detail))
      } else if (rec.type === 'peer_message') {
        // Another session wrote to this one. Close whatever bubble is open and render the
        // delivery in place, so it reads as part of the conversation rather than appearing
        // out of nowhere after a reload (which is all the history feed could ever do).
        const who = (rec.sender as string) || 'another session'
        const body = (rec.text as string) || ''
        if (body) setMessages(prev => [...finalizeStreaming(prev), makeUserMsg(`↔ ${who} · ${body}`)])
      } else if (rec.type === 'compact') {
        // The CLI finished a native compaction — its own auto-compaction (possibly mid-turn) or a
        // `/compact`: the SAME session goes on from the model's summary. Draw the divider now (the
        // summary itself arrives with the next history read) and drop the meter to the size after.
        const c = rec as unknown as ChatEventCompact
        setMessages(prev => [...finalizeStreaming(prev),
          { id: nextId(), role: 'compact', text: '', tools: [], streaming: false, ts: now }])
        if (typeof c.post_tokens === 'number') {
          const after = c.post_tokens
          setContextTokens(prev => { setPrevContextTokens(prev); return after })
          setContextWarnFromBackend(false)
        }
        if (isCompactingRef.current) {
          if (compactFallbackTimerRef.current !== null) { clearTimeout(compactFallbackTimerRef.current); compactFallbackTimerRef.current = null }
          isCompactingRef.current = false
          setIsCompacting(false)
          setTimeout(() => setCompactToast(false), 4000)
        }
      } else if (rec.type === 'model_info') {
        const mi = rec as unknown as {
          requested: string; served: string; fallback?: boolean
          generation?: boolean; expected?: string | null; reason?: string | null
        }
        if (mi.fallback) {
          const strip: ChatMessage = {
            id: nextId(), role: 'model_fallback', text: '', tools: [], streaming: false, ts: now,
            modelFallback: {
              requested: mi.requested, served: mi.served,
              expected: mi.expected ?? null, generation: !!mi.generation,
              reason: mi.reason ?? null,
            },
          }
          setMessages(prev => [...prev, strip])
        }
      }
      // rate_limit / preset — no canvas effect.
      // First assistant output clears the live compaction indicator.
      if (isCompactingRef.current && (rec.type === 'text_delta' || rec.type === 'text' || rec.type === 'tool')) {
        if (compactFallbackTimerRef.current !== null) { clearTimeout(compactFallbackTimerRef.current); compactFallbackTimerRef.current = null }
        isCompactingRef.current = false
        setIsCompacting(false)
        setTimeout(() => setCompactToast(false), 4000)
      }
      return
    }

    if (evt.kind === 'run_start') {
      hydratedCompletedTurnRef.current = false
      const isBg = evt.source === 'bg'
      // The server already stripped SDK service blocks from `prompt` at the _bus_publish
      // boundary (webapp.py) — prompt_service_only means the ENTIRE original prompt was one
      // (e.g. a background <task-notification> wake-up drained through the ordinary chat/card
      // lane, not the dedicated 'bg' source). `evt.prompt` is now "": render this like a 'bg'
      // turn (no user bubble) instead of an empty one, so a harness-internal wake never shows
      // up as a blank or (pre-fix) raw-XML chat bubble.
      const hideUserBubble = isBg || evt.prompt_service_only === true
      busActiveRef.current = true
      setMessages(prev => {
        // spec-063 Stage 2a: own send — sendMessage already appended the optimistic
        // user+assistant pair; the run_start mirrored back over the bus must not duplicate it.
        const tail = prev.slice(-2)
        const isOptimisticOwn = !isBg && tail.length === 2 && tail[0].role === 'user' &&
          tail[0].text === evt.prompt && tail[1].role === 'assistant' &&
          (!!tail[1].streaming || tail[1].id === ownPlaceholderIdRef.current)
        // spec-098 P4: the rows learn their run (a live row has no transcript uuid to anchor
        // "Forget from here" on until the next history read).
        const rid = typeof evt.run_id === 'string' && evt.run_id ? evt.run_id : undefined
        if (isOptimisticOwn) {
          ownPlaceholderIdRef.current = null
          if (!rid) return prev
          return [...prev.slice(0, -2), { ...tail[0], runId: rid }, { ...tail[1], runId: rid }]
        }
        // spec-088: our own QUEUED message being drained. The queued ack stripped the
        // assistant half and left a lone user bubble marked queued:true, so the shape above
        // does not match and the bubble used to be rendered a second time (both visible
        // for the whole turn, one still badged). Clear the badge and open the turn.
        const lone = prev[prev.length - 1]
        const isOwnQueued = !isBg && !!lone && lone.role === 'user' && !!lone.queued &&
          lone.text === evt.prompt
        if (isOwnQueued) {
          const assistantMsg: ChatMessage = { ...makeAssistantMsg(), ...(rid ? { runId: rid } : {}) }
          return [...prev.slice(0, -1), { ...lone, queued: false, ...(rid ? { runId: rid } : {}) }, assistantMsg]
        }
        // Foreign/background run: heal any dangling open bubble, then open the new turn.
        const fin = finalizeStreaming(prev)
        const assistantMsg: ChatMessage = {
          ...makeAssistantMsg(), ...(isBg ? { bgRun: true } : {}), ...(rid ? { runId: rid } : {}),
        }
        if (hideUserBubble) return [...fin, assistantMsg]  // 🌙 no user-visible prompt to show
        const prefix = evt.source === 'card' ? '🗂 card: ' : evt.source === 'tg' ? '📱 TG: ' : ''
        return [...fin, { ...makeUserMsg(prefix + evt.prompt), ...(rid ? { runId: rid } : {}) }, assistantMsg]
      })
      setRun({ startedAt: now, lastEventAt: now, currentTool: null, source: isBg ? 'bg' : 'card' })

    } else if (evt.kind === 'steer') {
      // spec-086: an operator message was injected into the running turn (CLI steering).
      // Close any open streaming bubble and render the user bubble at its arrival point —
      // the next text/tool chunk opens a fresh assistant bubble (appendChunk semantics).
      // No busActiveRef gate: the operator's own injected message must never be hidden
      // by a missed run_start.
      // Dedup against our OWN steer: sendMessage's {type:'steered'} handler already rendered
      // this exact user bubble locally the instant the ack came back (it does not wait for
      // this bus event, which may be delayed or dropped by a dead bus connection — see the
      // DIRECT_STREAM_FALLBACK_MS comment). Skip re-adding it; still render for a PEER
      // tab/session that steered the same turn, which has no local bubble to dedup against.
      if (evt.text) setMessages(prev => {
        // spec-088: this bus event can beat our own {type:'steered'} ack. The optimistic
        // [user, assistant(streaming, empty)] pair is then still intact, so "is the last
        // message this user bubble?" saw the empty placeholder, not the bubble, and pushed a
        // duplicate. Retract a trailing EMPTY streaming placeholder before deduping; a
        // placeholder that already has content is a real answer and stays.
        const tail = prev[prev.length - 1]
        const emptyPlaceholder = !!tail && tail.role === 'assistant' && !!tail.streaming &&
          !tail.text && tail.tools.length === 0 && !tail.error
        const base = emptyPlaceholder ? prev.slice(0, -1) : finalizeStreaming(prev)
        const last = base[base.length - 1]
        if (last && last.role === 'user' && last.text === evt.text) return base
        return [...base, makeUserMsg(evt.text)]
      })

    } else if (evt.kind === 'text') {
      if (!busActiveRef.current) return
      // Compaction ended — first text output means the turn resumed.
      if (isCompactingRef.current) {
        if (compactFallbackTimerRef.current !== null) { clearTimeout(compactFallbackTimerRef.current); compactFallbackTimerRef.current = null }
        isCompactingRef.current = false
        setIsCompacting(false)
        setTimeout(() => setCompactToast(false), 4000)
      }
      setRun(r => r ? { ...r, lastEventAt: now, currentTool: null } : r)
      setMessages(prev => (evt as { note?: boolean }).note
        ? appendNote(prev, evt.text)
        : appendChunk(prev, { kind: 'text', text: evt.text }))

    } else if (evt.kind === 'tool') {
      if (!busActiveRef.current) return
      // Compaction ended — first tool call means the turn resumed.
      if (isCompactingRef.current) {
        if (compactFallbackTimerRef.current !== null) { clearTimeout(compactFallbackTimerRef.current); compactFallbackTimerRef.current = null }
        isCompactingRef.current = false
        setIsCompacting(false)
        setTimeout(() => setCompactToast(false), 4000)
      }
      const tool: ChatToolCall = evt.tool
      setRun(r => r ? { ...r, lastEventAt: now, currentTool: tool } : r)
      setMessages(prev => appendChunk(prev, { kind: 'tool', tool }))

    } else if (evt.kind === 'subagent') {
      // Spec-035: sub-agent lane — process bus subagent events when not streaming on this tab.
      if (!busActiveRef.current) return
      const sEvt = evt as ActivityEventSubagent
      // Dedupe: skip if this (task_id, subtype) combination was already processed via POST stream.
      // spec-085 Phase 3: subtype "text" is a repeating stream, not a lifecycle edge — the
      // (task_id, subtype) key would drop every block after the first, so it is exempt
      // (seq-gating at the top of this handler already prevents replay duplicates).
      if (sEvt.subtype !== 'text') {
        const dedupeKey = `${sEvt.task_id}:${sEvt.subtype}`
        if (seenSubagentKeysRef.current.has(dedupeKey)) return
        seenSubagentKeysRef.current.add(dedupeKey)
      }
      setSubagents(prev => applySubagentEvent(prev, sEvt))

    } else if (evt.kind === 'run_end') {
      hydratedCompletedTurnRef.current = false
      // NOTE: do NOT early-return when !busActiveRef. A run_end for a turn we never adopted
      // (missed run_start, or RC#2 auto-continue's server-side 2nd turn) must still pull the
      // finished answer into the canvas — otherwise it only appears on the next user action
      // ("message shows up the moment I type"). run_end reaches here only when we're not
      // POST-streaming (gated by the streamingRef check above) and only for our chat_id
      // (gated at the top of this handler), so hydrating is safe. (cards 3f7ada / 033318)
      const wasActive = busActiveRef.current
      busActiveRef.current = false
      wasServerRunningRef.current = false
      setRun(null)
      setServerStartedAt(null)
      setSubagents([])
      seenSubagentKeysRef.current = new Set()
      if (wasActive) {
        // We rendered this turn live via the bus — finalize the open bubble. No SYNCHRONOUS
        // hydrate (it races the NEXT turn's live events and flickers); the debounced reconcile
        // hydrates only if the session stays idle, so a turn whose content events were dropped
        // still lands its final text. (spec-071)
        setMessages(prev => finalizeStreaming(prev))
        scheduleCompletionReconcile()
      } else {
        // A turn we never adopted (missed run_start / origin outside this tab) just ended —
        // its answer is NOT in our buffer, so pull canonical history once to land it. (3f7ada)
        hydrateFromServer(() => false)
      }
      // Spec-041 A2: drain queued message on bus-originated turn completion.
      drainQueue()
      // Compaction resolves when run ends (covers edge-case where no text/tool arrived).
      if (isCompactingRef.current) {
        if (compactFallbackTimerRef.current !== null) { clearTimeout(compactFallbackTimerRef.current); compactFallbackTimerRef.current = null }
        isCompactingRef.current = false
        setIsCompacting(false)
        setTimeout(() => setCompactToast(false), 4000)
      }

    } else if (evt.kind === 'auto_compact') {
      // An opted-in chat crossed the threshold: a `/compact` now sits at the head of the queue
      // and runs as its own turn in the SAME session (the queue strip shows it).
      setRotateToast(t['chat.auto_compact_toast'])
      setTimeout(() => setRotateToast(null), 6000)

    } else if (evt.kind === 'auto_rotated') {
      // Session crossed the cost cap and was auto-rotated WITH a handoff. The session_id is
      // already cleared server-side; reflect it: drop the stale (large) context display and clear
      // any warn banner so the fresh session starts clean. Next turn injects the handoff summary.
      setAutoRotatedToast(true)
      setTimeout(() => setAutoRotatedToast(false), 6000)
      setContextTokens(null)
      setPrevContextTokens(null)
      setContextWarnFromBackend(false)
      setWarnDismissedAtTokens(null)

    } else if (evt.kind === 'session_rotated') {
      // Reset completed server-side (emitted for BOTH manual /reset and auto-rotate).
      // Always refresh the session selector so its button stops showing the now-closed session.
      setSessionReloadKey(k => k + 1)
      // For a MANUAL reset, also re-sync the chat view to the fresh (empty) session. The
      // in-component handleRotate continuation that normally does this is LOST if the chat
      // remounted or the page reloaded during the up-to-a-minute haiku handoff (mobile screen
      // lock, orientation flip, refresh) — this bus event is then the only recovery path, and
      // without it the old transcript stays on screen and the chat never switches to the new
      // session. (Auto-rotate is post-turn: the auto_rotated branch above resets the counter and
      // the completed transcript intentionally stays.) Null the stale session id first so the
      // hydrate reads the new session, not the old transcript; hydrate fills the handoff card
      // from /live and correctly reconstructs a queued message that drained into the new session.
      // Idempotent with handleRotate on the normal (non-remount) path.
      if (evt.trigger !== 'auto') {
        activeSessionIdRef.current = null
        if (effectiveChatId) setChats(prev => prev.map(c => c.id === effectiveChatId ? { ...c, session_id: null } : c))
        setContextTokens(null)
        setPrevContextTokens(null)
        setContextWarnFromBackend(false)
        setWarnDismissedAtTokens(null)
        setLastCacheHitPct(null)
        setLastFreshTokens(null)
        let cancelled = false
        hydrateFromServer(() => cancelled)
      }

    } else if (evt.kind === 'session_deleted') {
      // spec-098: a whole session was deleted (from any window). Refetch the list everywhere; if it
      // was THIS chat's session, clear the feed exactly like after a Reset.
      setSessionReloadKey(k => k + 1)
      const mine = chats.find(c => c.id === effectiveChatId)
      const fields = PROVIDER_IDS.map(p => continuityField(p)).filter((f): f is string => !!f)
      const ids = mine ? fields.map(f => (mine as unknown as Record<string, string | null | undefined>)[f]) : []
      if (deletedChatSession(evt, effectiveChatId, ids)) {
        clearFeed()
        activeSessionIdRef.current = null
        if (effectiveChatId) {
          const cleared = Object.fromEntries(fields.map(f => [f, null]))
          setChats(prev => prev.map(c => c.id === effectiveChatId ? { ...c, ...cleared } : c))
        }
        setContextTokens(null)
        setPrevContextTokens(null)
        setContextWarnFromBackend(false)
        setWarnDismissedAtTokens(null)
        setLastCacheHitPct(null)
        setLastFreshTokens(null)
        let cancelled = false
        hydrateFromServer(() => cancelled)
      }

    } else if (evt.kind === 'chat_forgotten') {
      // spec-098 P4: turns were cut from a chat's session (from any window, this one included).
      // The window that ran the forget refetches in its own handler; this refetches the rest.
      if (chatForgottenAffectsMe(evt, effectiveChatId, activeSessionIdRef.current)) refetchAfterForget()

    } else if (evt.kind === 'forget_residue') {
      pushForgetToast({ residue: residueMessage(evt.clean, evt.hits, evt.truncated) })

    } else if (evt.kind === 'rate_limit_prompt') {
      // spec-051: limit hit, project policy is "ask" → surface the Yes/No prompt.
      setResumePrompt({ deferredId: evt.deferred_id, resetsAt: evt.resets_at_display || '' })
      setResumeRemember(false)

    } else if (evt.kind === 'plan_ready') {
      // spec-080: a plan awaits approval. The bus preview is bounded — fetch the full
      // record so the card shows the complete plan body.
      {
        const e = evt as unknown as { plan_id: string; chat_id?: string | null; plan_text_preview?: string }
        if (!e.chat_id || !effectiveChatId || e.chat_id === effectiveChatId) {
          setPlanPrompt({ planId: e.plan_id, chatId: e.chat_id ?? null,
                          planText: e.plan_text_preview || '' })
          setPlanRejecting(false)
          setPlanFeedback('')
          api.planGet(projectId, e.plan_id).then(rec => {
            if (rec && rec.plan_text) {
              setPlanPrompt(p => (p && p.planId === e.plan_id)
                ? { ...p, planText: String(rec.plan_text), planFilePath: rec.plan_file_path ?? null }
                : p)
            }
          }).catch(() => { /* preview already shown */ })
        }
      }

    } else if (evt.kind === 'tool_ready') {
      // spec-082 A: one tool call awaits allow/deny. The bus event already carries the full
      // (capped) preview — no follow-up fetch needed.
      {
        const e = evt as unknown as { decision_id: string; chat_id?: string | null;
                                      tool_name: string; tool_preview?: string }
        if (!e.chat_id || !effectiveChatId || e.chat_id === effectiveChatId) {
          setToolPrompt({ decisionId: e.decision_id, chatId: e.chat_id ?? null,
                          toolName: e.tool_name || 'Tool', preview: e.tool_preview || '' })
          setToolDenying(false)
          setToolFeedback('')
        }
      }

    } else if (evt.kind === 'tool_decided') {
      // Decision landed (this tab, a peer tab, or the gate's own timeout) — clear the card.
      {
        const e = evt as unknown as { decision_id: string }
        setToolPrompt(p => (p && p.decisionId === e.decision_id) ? null : p)
      }

    } else if (evt.kind === 'plan_decided') {
      // spec-080: decision landed (this tab or a peer). Clear the card; on approve also
      // auto-off the local toggle (client half of the server's plan_mode reset).
      {
        const e = evt as unknown as { plan_id: string; approved?: boolean }
        setPlanPrompt(p => (p && p.planId === e.plan_id) ? null : p)
        if (e.approved) handlePlanModeChange(false)
      }

    } else if (evt.kind === 'peer_message') {
      // A delivery from another session that landed while no turn was running. The mid-turn
      // copy rides the turn's own SSE stream (rec.type === 'peer_message'); this is the idle
      // path, which used to be dropped in the engine's drain loop entirely.
      {
        const e = evt as unknown as { sender?: string | null; text?: string }
        const who = e.sender || 'another session'
        const body = e.text || ''
        if (body) setMessages(prev => [...finalizeStreaming(prev), makeUserMsg(`↔ ${who} · ${body}`)])
      }

    } else if (evt.kind === 'compact') {
      // Spec-039: native CLI auto-compact fired — session is kept, context is smaller.
      // Show a persistent live indicator for the duration of compaction (can be 30–60s),
      // plus the bottom-right toast. The indicator clears when assistant output resumes.
      void (evt as ActivityEventCompact) // type assertion for exhaustiveness
      setCompactToast(true)
      setIsCompacting(true)
      isCompactingRef.current = true
      // Fallback safety: force-clear after 120s to prevent a stuck ghost indicator.
      if (compactFallbackTimerRef.current !== null) clearTimeout(compactFallbackTimerRef.current)
      compactFallbackTimerRef.current = setTimeout(() => {
        compactFallbackTimerRef.current = null
        setIsCompacting(false)
        isCompactingRef.current = false
        setCompactToast(false)
      }, 120_000)

    } else if (evt.kind === 'board_event') {
      // Spec-052: board event — insert a slim pseudo-row in the chat stream.
      // Board strips are live-only (not replayed into chat on reload); the dedup
      // is defensive against any same-event double-delivery on the live stream.
      const bEvt = evt as ActivityEventBoard
      const dedupeKey = boardEventKey(bEvt)
      if (seenBoardEventKeysRef.current.has(dedupeKey)) return
      seenBoardEventKeysRef.current.add(dedupeKey)
      setMessages(prev => [...prev, boardEventToMsg(bEvt)])
    }
  })

  const handleSessionChange = useCallback(() => {
    abortRef.current?.abort()
    clearFeed()
    setStreaming(false)
    setError('')
    setRun(null)
    setQueueItems([])
    setQueueEditId(null)
    busActiveRef.current = false
    setContextTokens(null)
    setPrevContextTokens(null)
    setAttachments([])
    setContextWarnFromBackend(false)
    setWarnDismissedAtTokens(null)
    setLastCacheHitPct(null)
    setLastFreshTokens(null)
    // Session change means the backend already updated ctx["sessions"]; omit the
    // session_id param so we always read the freshly-activated session from the server.
    api.sessionHistory(projectId)
      .then(res => { adoptHistoryWindow(res); setMessages(histToMessages(res.messages)); setContextTokens(res.context_tokens != null ? res.context_tokens : null); if (res.context_window != null && res.context_window > 0) setContextWindow(res.context_window); if (res.context_warn_at != null && res.context_warn_at > 0) setContextWarnAt(res.context_warn_at); if (res.context_warn_red != null && res.context_warn_red > 0) setContextWarnRed(res.context_warn_red); if (res.context_rotate_at != null && res.context_rotate_at > 0) setContextRotateAt(res.context_rotate_at) })
      .catch(() => setMessages([]))
  }, [projectId, adoptHistoryWindow, clearFeed])

  async function uploadFile(file: File): Promise<{ path: string; url?: string }> {
    const form = new FormData()
    form.append('file', file)
    const res = await fetch(`/api/projects/${projectId}/upload`, {
      method: 'POST', credentials: 'include', body: form,
    })
    if (!res.ok) throw new Error(await res.text().catch(() => res.statusText))
    const data = await res.json()
    return { path: data.path as string, url: data.url as string | undefined }
  }

  function addFiles(files: FileList | File[]) {
    Array.from(files).forEach(file => {
      const id = `att-${Date.now()}-${Math.random().toString(36).slice(2)}`
      setAttachments(prev => [...prev, { id, name: file.name, uploading: true }])
      uploadFile(file)
        .then(({ path, url }) => setAttachments(prev => prev.map(a => a.id === id ? { ...a, uploading: false, path, url } : a)))
        .catch(e => setAttachments(prev => prev.map(a => a.id === id ? { ...a, uploading: false, error: String(e?.message || e) } : a)))
    })
  }

  // Spec-041 A3: drainQueue no longer re-sends messages — the backend is the sole
  // deliverer.  This function only refreshes the queue display so the panel stays in
  // sync as the backend drains queued items.  Called from sendMessage finally, bus
  // run_end, and /live poll completion — same call sites as before.
  const drainQueue = useCallback(() => {
    const currentProjectId = projectIdRef.current
    api.chatQueue(currentProjectId)
      .then(res => {
        if (projectIdRef.current === currentProjectId) {
          setQueueItems(res.items)
        }
      })
      .catch(() => {/* non-critical — stale display is acceptable */})
  }, [])

  // `bare`: a cockpit-issued command (the reset modal's /compact) — sent without the composer's
  // per-turn modes, which belong to the operator's next real message (plan/ask mode would gate or
  // hold the command; ultracode would arm a complement for a turn that has no model reply).
  const sendMessage = useCallback(async (overrideText?: string, opts?: { bare?: boolean }) => {
    if (!composerReady) return
    hydratedCompletedTurnRef.current = false
    // spec-087: one id per send, carried to whichever lane takes it (direct / steer / queue).
    // The server writes a trace line per stage under this id, so "my message vanished" becomes
    // a lookup instead of a guess — and a message with a `recv` line but nothing after it
    // points at the server, while no `recv` at all points at the client or the network.
    const msgId = `m-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
    const text = (overrideText ?? input).trim()

    const readyFiles = overrideText === undefined ? attachments.filter(a => a.path) : []
    const effectiveText = text || (readyFiles.length > 0 ? t['chat.look_at_files'] : '')
    if (!effectiveText) return

    // spec-089 §5: a local CLI command (/goal, /clear, /compact, /model, /effort, /mcp) only
    // takes effect at a turn boundary — steer-injection weaves it into the CLI's OWN turn
    // (not a boundary), and the ordinary queue waits behind the current turn. Block the send
    // here rather than let it fall into either; the "needs idle CLI" banner rendered near the
    // composer offers the urgent interrupt-and-send action (sendUrgent) instead. The composer
    // text is left untouched — the operator can still edit, dismiss, or wait it out.
    if ((streaming || run != null) && overrideText === undefined && isLocalCliCommand(text)) {
      return
    }

    // spec-089 §5: 🎯 goal chip. Applied only once the send actually proceeds (past the
    // urgent-send gate above) — sendUrgent applies the same side effect for its own lane.
    applyGoalCommand(text)

    // Card f3e7fb: enqueue ONLY while THIS client is actively streaming a direct /chat
    // turn (reliable local truth). Do NOT gate on busActiveRef — it goes stale (missed
    // run_end on a dropped SSE / a card run that ended / an orientation remount), and a
    // stale-true ref silently shunts a message meant for an IDLE agent into the queue,
    // where it only wakes via the 3s backstop (feels dead) and renders out of order.
    // The SERVER is the single authority on "busy": a genuinely active run returns a
    // {type:"queued"} event and the handler below retracts the optimistic bubbles.
    // Card 38159b: also enqueue while a session restart/handoff is in progress — the
    // backend holds the run-lock for the whole haiku summary, so the operator can keep
    // typing and the message auto-delivers to the fresh session once rotation completes.
    if ((streaming || rotating) && overrideText === undefined) {
      const filePaths = readyFiles.map(a => `attached file: ${a.path}`)
      const fullText = filePaths.length > 0 ? `${effectiveText}\n\n${filePaths.join('\n')}` : effectiveText
      setInput('')
      setAttachments([])
      // spec-086: try steering — the server injects the message into the RUNNING turn
      // (terminal Claude Code behaviour) and the bus 'steer' event renders the user
      // bubble at its true in-turn position. Non-steerable turn (plan/ask gate, codex,
      // rotation) → the server enqueues it instead, same as the old chatQueueAdd path.
      // spec-088: remember which chat this follow-up belongs to. The ack lands later; if the
      // operator switched chats in between, rendering into the now-active chat put the bubble
      // in the wrong transcript (and it "appeared" only after a reload of the right one).
      const steerChatId = effectiveChatId
      api.chatSteer(projectId, fullText, effectiveChatId || undefined, msgId)
        .then(res => {
          if (effectiveChatIdRef.current !== steerChatId) {
            if (steerChatId) setChatActivity(prev => prev[steerChatId] === 'ready' ? prev : { ...prev, [steerChatId]: 'running' })
            return
          }
          if (!res.steered && res.item) {
            // Not steerable → the server queued it. Render the bubble anyway (marked pending),
            // for the same reason as the ack path above: the queue panel alone is not a trace.
            setQueueItems(prev => [...prev, res.item!])
            setMessages(prev => {
              const fin = finalizeStreaming(prev)
              const last = fin[fin.length - 1]
              if (last && last.role === 'user' && last.text === fullText) return fin
              return [...fin, { ...makeUserMsg(fullText), queued: true }]
            })
            return
          }
          // Steered: render the user bubble HERE, from the ack. Waiting for the bus 'steer'
          // mirror was the bug — before spec-086 this branch always pushed the message into
          // the visible queue panel, so it could never vanish; after it, a bus that is dead or
          // lagging (the whole premise of DIRECT_STREAM_FALLBACK_MS) left the operator's
          // follow-up with NO on-screen trace at all, which reads as "it wasn't sent".
          // The bus 'steer' handler dedups against this exact bubble by text.
          setMessages(prev => {
            const fin = finalizeStreaming(prev)
            const last = fin[fin.length - 1]
            if (last && last.role === 'user' && last.text === fullText) return fin
            return [...fin, makeUserMsg(fullText)]
          })
        })
        .catch(() => { setError(t['chat.send_failed']) })
      return
    }

    const filePaths = readyFiles.map(a => `attached file: ${a.path}`)
    const fullPrompt = filePaths.length > 0 ? `${effectiveText}\n\n${filePaths.join('\n')}` : effectiveText

    // What the composer held, so a turn the server REFUSES (signed-out subscription, provider
    // off, backend down) gives the operator their text back instead of eating it.
    const restoreInput = overrideText === undefined ? input : null
    const restoreAttachments = overrideText === undefined ? attachments : null
    if (overrideText === undefined) { setInput(''); setAttachments([]) }
    setError('')
    setStreaming(true)
    // Sync the ref NOW — the useEffect that mirrors `streaming` only runs after render, and
    // the /live poll (which bails out while this ref is true) would otherwise be free to fire
    // in that window, see a server that has not taken the run lock yet, and clear the run we
    // are about to start. Mirrors the same synchronous flip on the way down (see finally).
    streamingRef.current = true
    // The chat this send belongs to. Checked in catch/finally — the operator may switch tabs
    // mid-turn, and by then the canvas belongs to a different chat.
    const sendChatId = effectiveChatId
    const startTs = Date.now()
    setRun({ startedAt: startTs, lastEventAt: startTs, currentTool: null, source: 'chat' })

    const userMsg = makeUserMsg(fullPrompt)
    const assistantMsg = makeAssistantMsg()
    ownPlaceholderIdRef.current = assistantMsg.id
    // Sending a message is an intentional action — re-pin to bottom regardless of scroll position.
    pinnedRef.current = true
    setShowNewMsgPill(false)
    // Finalize any stale open streaming bubble (a missed run_end can leave a '…' bubble)
    // so the new turn appends cleanly at the bottom, not around the leftover. No-op when
    // the last message isn't an open assistant bubble.
    setMessages(prev => [...finalizeStreaming(prev), userMsg, assistantMsg])

    const ac = new AbortController()
    abortRef.current = ac
    // Track whether the stream ended with a clean 'result'. If not (SSE dropped mid-turn:
    // network / client eviction / server restart), the turn may have finished on the server
    // in the background with its answer only in history — we recover it in finally. (chopped-reply bug)
    let gotResult = false
    // An `error` frame is a clean end too: the server finished the turn and said why. Re-hydrating
    // after it replaces the error and the just-sent message with history, which for a chat whose
    // FIRST turn failed (no provider session yet, e.g. a Grok chat right after a switch) is empty.
    let gotError = false
    // spec-071 stall watchdog: with server heartbeats every ~20s, prolonged byte-silence means
    // the socket died without a FIN/RST (tunnel drop / mobile background kill). The hung fetch
    // would otherwise never settle — streamingRef stays true and gates EVERY recovery path,
    // freezing the canvas until the next send. Abort it ourselves and recover immediately.
    let lastByteAt = Date.now()
    let watchdogTripped = false
    const watchdog = window.setInterval(() => {
      if (Date.now() - lastByteAt > CHAT_STREAM_STALL_MS) {
        watchdogTripped = true
        ac.abort()
      }
    }, 15000)

    try {
      const res = await fetch(`/api/projects/${projectId}/chat`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        // Spec-037: pass active chat_id so the backend writes session_id to the right chat entry
        body: JSON.stringify({ prompt: fullPrompt, msg_id: msgId, think_mode: thinkMode, ...(ultracode && !opts?.bare ? { ultracode: true } : {}), ...(planMode && !opts?.bare ? { plan_mode: true } : {}), ...(askMode && !planMode && !opts?.bare && askModeSupportedRef.current ? { ask_mode: true } : {}), auto_rotate: activeProvider === 'claude' ? autoRotate : false, ...(effectiveChatId ? { chat_id: effectiveChatId } : {}) }),
        signal: ac.signal,
      })

      if (!res.ok || !res.body) {
        const errText = await res.text().catch(() => res.statusText)
        let errBody: unknown = null
        try { errBody = JSON.parse(errText) } catch { /* not JSON */ }
        if (!res.ok) {
          // A refusal is a clean end, like an `error` frame: the turn never ran, so history has
          // none of it, and the recovery hydrate in `finally` used to replace the feed with that
          // history — the message and the reason vanished together ("my message just disappears"
          // when the chat's subscription was signed out).
          gotError = true
          if (restoreInput !== null) {
            setInput(cur => (cur ? cur : restoreInput))
            if (restoreAttachments) setAttachments(cur => (cur.length ? cur : restoreAttachments))
          }
        }
        // The server's sentence, not the JSON around it ("grok is not enabled for this project").
        throw Object.assign(new Error(errorTextFromBody(errText)), {
          loginAccount: loginRequiredAccount(errBody),
        })
      }

      // Seq of the latest tool frame on this stream: a 'text' after it closes a NEW block (see
      // the canonical-final repair below).
      let lastPostToolSeq = -1
      await readSseStream(
        res.body,
        (line) => {
          // Any frame — including `: ping` heartbeats — proves the socket is alive. (spec-071)
          lastByteAt = Date.now()
          const evt = parseSseLine(line)
          if (!evt) return
          const frameSeq = (evt as unknown as { seq?: number }).seq
          if (evt.type === 'tool' && typeof frameSeq === 'number') lastPostToolSeq = frameSeq
          const toolSeqBefore = lastPostToolSeq

          const now = Date.now()
          if (evt.type === 'text_delta' || evt.type === 'text') {
            setRun(r => r ? { ...r, lastEventAt: now, currentTool: null } : r)
          } else if (evt.type === 'tool') {
            const { type: _t, ...toolFields } = evt as unknown as Record<string, unknown>
            setRun(r => r ? { ...r, lastEventAt: now, currentTool: toolFields as unknown as RichTool } : r)
          } else if (evt.type === 'result' || evt.type === 'done' || evt.type === 'error') {
            setRun(null)
          }
          if (evt.type === 'error') gotError = true
          if (evt.type === 'result') {
            gotResult = true
            const evtAny = evt as unknown as Record<string, unknown>
            // Spec-043 C fix: update on any numeric context_tokens (including 0) so a fresh
            // session with 0 tokens clears the stale large value instead of letting it linger.
            // The old guard (`> 0`) caused the "104k stale value" bug after rotate.
            if (typeof evtAny.context_tokens === 'number') {
              // Snapshot the prior value before overwriting — feeds the growth delta badge.
              setContextTokens(prev => { setPrevContextTokens(prev); return evtAny.context_tokens as number })
            }
            if (typeof evtAny.context_window === 'number' && (evtAny.context_window as number) > 0) {
              setContextWindow(evtAny.context_window as number)
            }
            if (typeof evtAny.context_warn_at === 'number' && (evtAny.context_warn_at as number) > 0) {
              setContextWarnAt(evtAny.context_warn_at as number)
            }
            if (typeof evtAny.context_warn_red === 'number' && (evtAny.context_warn_red as number) > 0) {
              setContextWarnRed(evtAny.context_warn_red as number)
            }
            if (typeof evtAny.context_rotate_at === 'number' && (evtAny.context_rotate_at as number) > 0) {
              setContextRotateAt(evtAny.context_rotate_at as number)
            }
            // Thread context_warn from backend → drive the banner's active flag. Do NOT wipe a
            // user dismissal here: the backend re-sends context_warn=true every turn while above
            // the threshold, which used to re-show the banner each turn (the ✕ felt broken). The
            // token-growth / escalation re-arm in the banner's own dismiss gate decides when a
            // dismissed banner should come back.
            setContextWarnFromBackend((evtAny as Record<string, unknown>).context_warn === true)
            // Spec-022: reset cache freshness countdown on every completed turn
            setLastTurnEndMs(now)
            // Spec-043 C: update cache-hit % and fresh tokens from the SSE result so the
            // tooltip cost signal reflects the most recent completed turn without a page reload.
            if (typeof evtAny.cache_hit_pct === 'number') {
              setLastCacheHitPct(evtAny.cache_hit_pct as number)
            }
            if (typeof evtAny.fresh_tokens === 'number') {
              setLastFreshTokens(evtAny.fresh_tokens as number)
            }
            // Spec-037: persist the SDK-assigned session_id into the chats state so that
            // subsequent hydrateFromServer calls can pass it directly to sessionHistory.
            // Without this, a fresh tab (session_id: null in chats state) would keep
            // passing null even after the first run assigned a real session_id — forcing
            // the server to fall back to ctx["sessions"] on every page reload.
            const newSid = typeof evtAny.session_id === 'string' ? evtAny.session_id : null
            if (newSid && effectiveChatId) {
              setChats(prev => prev.map(c => c.id === effectiveChatId ? { ...c, session_id: newSid } : c))
              activeSessionIdRef.current = newSid
            }
          }
          // Spec-039: "rotation" SSE event is no longer emitted by the backend (auto-rotation
          // was removed). This block is a graceful no-op kept for backwards compatibility in
          // case an older server instance is running during a deploy transition.

          // Spec-041 A3: backend was busy — message was enqueued server-side instead of
          // starting a turn.  Stop streaming state, remove the optimistic bubbles that were
          // appended for this send, and refresh the queue display.  The backend drain loop
          // (or the lock-release drain) will deliver the message and emit run_start/run_end
          // on the activity bus so the tab re-renders the real turn.
          // spec-086: the server injected this send into the RUNNING turn (steering). Render
          // the user bubble NOW, from this ack — do NOT wait for the bus 'steer' mirror,
          // which may be delayed or dropped by a dead bus connection and leave the operator's
          // own message invisible until reload (card: "sent message doesn't appear in chat").
          // Only the optimistic ASSISTANT placeholder is retracted (this send did not open a
          // fresh turn — the turn continues elsewhere and will open its own bubble via bus
          // content events, or the direct-stream fallback above if this tab owns that turn).
          // The bus 'steer' handler dedups against this exact bubble by text, so whichever of
          // the two arrives is a no-op for the other. Do NOT touch `run`: a foreign turn is
          // still live and its bar must survive this ack.
          if (evt.type === 'steered') {
            setStreaming(false)
            setMessages(prev => {
              const last = prev[prev.length - 1]
              return last && last.role === 'assistant' && last.streaming ? prev.slice(0, -1) : prev
            })
            return
          }

          if (evt.type === 'queued') {
            setStreaming(false)
            setRun(null)
            // duplicate:true means the server DROPPED this text — it is neither running nor
            // queued (the guard absorbs a mobile OptionPicker double-submit, but it fires on
            // any text equal to the running prompt or a queued item, so a deliberate re-send
            // is eaten too). Deleting the bubble here is what made a message "vanish": the
            // operator's own words disappeared with no queue entry and no error. Keep the
            // user bubble, drop only the assistant placeholder, and say why.
            if (evt.duplicate) {
              setMessages(prev => {
                const last = prev[prev.length - 1]
                return last && last.role === 'assistant' && last.streaming ? prev.slice(0, -1) : prev
              })
              setError(t['chat.duplicate_dropped'])
              return
            }
            // Keep the operator's user bubble; drop only the assistant placeholder. Deleting
            // the user bubble here is what made a queued message "vanish": it survived solely
            // as a row in the queue panel, so a racing refresh, a different chat_id or a
            // scrolled-away panel left the send with no on-screen trace at all. The bubble is
            // where you SEE it; the panel is where you edit or drop it. The effect below marks
            // it pending and unmarks it when the server's queue no longer holds that text.
            setMessages(prev => {
              const last = prev[prev.length - 1]
              const withoutPlaceholder = last && last.role === 'assistant' && last.streaming
                ? prev.slice(0, -1) : prev
              const tail = withoutPlaceholder[withoutPlaceholder.length - 1]
              if (tail && tail.role === 'user') {
                return [...withoutPlaceholder.slice(0, -1), { ...tail, queued: true }]
              }
              return withoutPlaceholder
            })
            // Refresh queue display from server so the newly-enqueued item appears.
            const currentProjectId = projectIdRef.current
            api.chatQueue(currentProjectId)
              .then(res => { if (projectIdRef.current === currentProjectId) setQueueItems(res.items) })
              .catch(() => {/* non-critical */})
            return
          }

          // First assistant output (any kind) clears the live compaction indicator.
          if (isCompactingRef.current && (evt.type === 'text_delta' || evt.type === 'text' || evt.type === 'tool')) {
            if (compactFallbackTimerRef.current !== null) { clearTimeout(compactFallbackTimerRef.current); compactFallbackTimerRef.current = null }
            isCompactingRef.current = false
            setIsCompacting(false)
            setTimeout(() => setCompactToast(false), 4000)
          }

          setMessages(prev => {
            // spec-063 Stage 2a: the direct POST body is normally a CONTROL channel only —
            // content (deltas/text/tools/subagents) and metrics finalization render exclusively
            // from the seq-ordered activity stream. Touching the canvas from here would race
            // the bus connection (two sockets, no ordering guarantee) and split bubbles: a
            // direct 'done' finalizing while bus deltas are still in flight re-opens a new
            // bubble mid-word — exactly the S1 fragmentation class.
            //
            // The one exception is DIRECT_STREAM_FALLBACK_MS: once THIS request has hard local
            // evidence the bus is dead for this turn (see the constant's comment), rendering
            // from here is strictly better than a blank canvas. Every branch below dedups by
            // seq against lastAppliedSeqRef — the SAME gate the bus path uses — so whichever of
            // the two channels delivers a given event first wins and the other is a no-op; no
            // double-render when the bus recovers mid-turn and replays what this already drew.
            const busDeadNow = Date.now() - lastBusEventAtRef.current > DIRECT_STREAM_FALLBACK_MS
            const applySeq = (): boolean => {
              const s = (evt as unknown as { seq?: number }).seq
              if (typeof s !== 'number') return true  // no seq (older server) — no dedup possible, apply anyway
              if (s <= lastAppliedSeqRef.current) return false
              lastAppliedSeqRef.current = s
              return true
            }
            switch (evt.type) {
              case 'text_delta':
                return busDeadNow && applySeq() ? appendDelta(prev, evt.text ?? '') : prev
              case 'text': {
                // A progress note never repairs an open bubble: it is drawn only when the bus is dead.
                if (evt.note) return busDeadNow && applySeq() ? appendNote(prev, evt.text) : prev
                if (busDeadNow) return applySeq() ? reconcileFinalText(prev, evt.text) : prev
                // Canonical-final safety net (bus looks alive): a just-opened subscription can
                // miss its first replay frame. The direct stream carries the same finalized
                // text in order. Only repair an already-open pure-text bubble; never
                // create/split bubbles here, so tool ordering and bus dedup semantics for the
                // common (bus-healthy) path remain unchanged.
                // The repair CONSUMES the frame's seq like every branch above. It used not to:
                // when this stream outran the bus, the end of the request closed the repaired
                // bubble, and the bus's own deltas for the same block, arriving after, opened a
                // second bubble with the same text (visible until the completion reconcile;
                // tests/e2e/test_bus_lag_no_duplicate.py). And it only repairs once the bus has
                // drawn every tool before this block — until then the open bubble is the
                // PREVIOUS block's.
                const last = prev[prev.length - 1]
                return last?.role === 'assistant' && last.streaming && last.tools.length === 0 &&
                  lastAppliedSeqRef.current >= toolSeqBefore && applySeq()
                  ? reconcileFinalText(prev, evt.text)
                  : prev
              }
              case 'tool': {
                if (!busDeadNow || !applySeq()) return prev
                const { type: _t, seq: _s, ...toolFields } = evt as unknown as Record<string, unknown>
                return appendChunk(prev, { kind: 'tool', tool: toolFields as unknown as ChatToolCall })
              }
              case 'result':
                // spec-088: with the bus dead, the direct stream is the ONLY carrier of the
                // turn's metrics + timestamp. There was no case here, so the bubble was
                // finalized bare (no ts, no tokens/cost) and the bus's later replay of the same
                // seq was a no-op — the turn stayed unstamped until a full reload.
                return busDeadNow && applySeq()
                  ? finalizeStreamingWithMetrics(prev, evt as unknown as ChatEventResult, Date.now())
                  : prev
              case 'error':
                // Terminal + needs immediate feedback; bus 'error' re-finalize is a no-op.
                return finalizeStreaming(prev, evt.error)
              default:
                return prev
            }
          })
        },
        ac.signal,
      )

      setMessages(prev => finalizeStreaming(prev))

    } catch (err) {
      // Suppress intentional aborts regardless of how the browser names the error.
      // AbortError is the spec name; TypeError: "Failed to fetch" / "The user aborted a request"
      // can appear in Chrome/Firefox when the signal fires mid-stream.
      // spec-071: a watchdog abort is NOT intentional — fall through so finally recovers.
      if (!watchdogTripped) {
        if (err instanceof Error && err.name === 'AbortError') return
        if (abortRef.current?.signal.aborted) return
        if (effectiveChatIdRef.current !== sendChatId) return
        // A dropped connection is not a dead turn — say so (lib/streamErrors).
        const msg = streamErrorText(err)
        setError(msg)
        const loginAccount = (err as { loginAccount?: string | null } | null)?.loginAccount || undefined
        setMessages(prev => {
          const next = finalizeStreaming(prev, msg)
          const last = next[next.length - 1]
          return loginAccount && last?.role === 'assistant' && last.error === msg
            ? [...next.slice(0, -1), { ...last, loginAccount }]
            : next
        })
      }
    } finally {
      window.clearInterval(watchdog)
      // Tab switch mid-turn: this send belongs to a chat the operator has left. The server keeps
      // the run going (api_project_chat is disconnect-resilient) and the bus keeps routing it by
      // chat_id — all we must do is stay off the canvas, which now belongs to another chat. Mark
      // the origin chat as busy so its background tab shows the working dot.
      // No early `return` here: a return inside finally swallows in-flight exceptions.
      const leftThisChat = effectiveChatIdRef.current !== sendChatId
      if (leftThisChat) {
        if (abortRef.current === ac) abortRef.current = null
        if (sendChatId) {
          setChatActivity(prev => prev[sendChatId] === 'ready' ? prev : { ...prev, [sendChatId]: 'running' })
        }
      } else {
        setStreaming(false)
        // Sync the ref NOW (the useEffect that mirrors `streaming` runs after render) so the
        // recovery hydrate below is not blocked by our own streamingRef guard in hydrateFromServer.
        streamingRef.current = false
        setRun(null)
        abortRef.current = null
        textareaRef.current?.focus()
        onProjectsReload()
        // "Your turn" chime. The App-level run_end handler also fires it (and covers
        // runs this tab never streamed); the throttle in playChime collapses the two.
        // Gated on gotResult so an intentional abort (stop / unmount) stays silent.
        if (gotResult) playChime('ok')
        // Recovery: if the stream never delivered a clean 'result', it was cut off (SSE drop /
        // eviction / restart). The turn often completes on the server in the background, leaving
        // our canvas on a truncated bubble that only "appears" (out of order) on the next send.
        // Pull authoritative server state now — it reconstructs a still-running turn from /live,
        // or replaces the buffer with canonical history if it already finished — so the full answer
        // lands in the right place. The /live poll keeps catching up if the turn is still running.
        // ac.signal.aborted distinguishes an INTENTIONAL abort (reset / session-change / unmount /
        // remount cleanup) — where recovery is unwanted — from an EXTERNAL drop (network / eviction /
        // restart), where it is exactly what's needed. A watchdog abort counts as external. (spec-071)
        if (!gotResult && !gotError && (watchdogTripped || !ac.signal.aborted)) hydrateFromServer(() => false)
        // Spec-041 A2: drain via shared helper (also called from bus/poll paths).
        drainQueue()
        // Ensure compaction indicator is cleared when the turn ends (covers error/abort paths).
        if (isCompactingRef.current) {
          if (compactFallbackTimerRef.current !== null) { clearTimeout(compactFallbackTimerRef.current); compactFallbackTimerRef.current = null }
          isCompactingRef.current = false
          setIsCompacting(false)
          setTimeout(() => setCompactToast(false), 4000)
        }
      }
    }
  }, [input, projectId, streaming, rotating, run, onProjectsReload, attachments, thinkMode, ultracode, planMode, askMode, autoRotate, effectiveChatId, activeProvider, composerReady, applyGoalCommand]) // eslint-disable-line react-hooks/exhaustive-deps -- queue/hydration callbacks use live refs

  // ── Inline "/" skill palette (derived state; the skill list is tiny, so recompute per render) ──
  // Open only while the whole input is a single leading-slash token ("/", "/lo", "/loop") — a space
  // (i.e. the operator started typing args) or any other text closes it.
  const _slashMatch = input.match(/^\/([\w-]*)$/)
  const slashQuery = _slashMatch ? _slashMatch[1].toLowerCase() : null
  const slashCatalog: Array<{ name: string; description: string; section: 'project' | 'global' }> =
    slashSkills || []
  const slashFiltered =
    slashQuery !== null
      ? slashCatalog.filter(s => s.name.toLowerCase().includes(slashQuery)).slice(0, 8)
      : []
  const slashOpen = slashQuery !== null && !slashDismissed && slashFiltered.length > 0

  // Lazy-load the skill list the first time the operator types "/".
  useEffect(() => {
    if (slashQuery !== null && slashSkills === null) {
      api.projectSkills(projectId)
        .then(r => setSlashSkills([
          ...r.project.map(s => ({ name: s.name, description: s.description, section: 'project' as const })),
          ...r.global.map(s => ({ name: s.name, description: s.description, section: 'global' as const })),
        ]))
        .catch(() => setSlashSkills([]))
    }
  }, [slashQuery, slashSkills, projectId])

  // Reset the highlight on every query change; clear the manual dismissal once we leave "/" context.
  useEffect(() => { setSlashIdx(0) }, [slashQuery])
  useEffect(() => { if (slashQuery === null) setSlashDismissed(false) }, [slashQuery])

  function pickSlash(name: string) {
    const next = `/${name} `
    setInput(next)
    setSlashDismissed(false)
    setTimeout(() => {
      const ta = textareaRef.current
      if (!ta) return
      ta.focus()
      ta.setSelectionRange(next.length, next.length)
    }, 0)
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    // "/" palette navigation takes precedence over send / newline.
    if (slashOpen) {
      if (e.key === 'ArrowDown') { e.preventDefault(); setSlashIdx(i => (i + 1) % slashFiltered.length); return }
      if (e.key === 'ArrowUp') { e.preventDefault(); setSlashIdx(i => (i - 1 + slashFiltered.length) % slashFiltered.length); return }
      if (e.key === 'Enter' || e.key === 'Tab') {
        e.preventDefault()
        const pick = slashFiltered[slashIdx] || slashFiltered[0]
        if (pick) pickSlash(pick.name)
        return
      }
      if (e.key === 'Escape') { e.preventDefault(); setSlashDismissed(true); return }
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      sendMessage()
    }
  }

  function handlePaste(e: React.ClipboardEvent<HTMLTextAreaElement>) {
    const files = Array.from(e.clipboardData.files)
    if (files.length > 0) {
      e.preventDefault()
      addFiles(files)
    }
  }

  function handlePromptSelect(text: string) {
    setInput(text)
    setShowPrompts(false)
    setTimeout(() => {
      const ta = textareaRef.current
      if (!ta) return
      ta.focus()
      const match = text.match(/\[[^\]]+\]/)
      if (match && match.index !== undefined) {
        ta.setSelectionRange(match.index, match.index + match[0].length)
      }
    }, 0)
  }

  function handleSkillSelect(text: string) {
    setInput(text)
    setShowSkills(false)
    setTimeout(() => {
      const ta = textareaRef.current
      if (!ta) return
      ta.focus()
      const pos = text.length
      ta.setSelectionRange(pos, pos)
    }, 0)
  }

  // ─── spec-092: the runtime switch (provider x account x model), per chat ────
  // Every dimension goes through the SAME compare-and-swap PATCH, because the server
  // validates the RESULTING state, not the patch in isolation: flipping the provider without
  // a compatible model is a 400, and two tabs racing each other is a 409 on the revision.
  const applyRuntimePatch = useCallback(async (
    patch: RuntimePatch,
    crossing?: { from: string; to: string; newThread: boolean },
  ) => {
    const chatId = effectiveChatIdRef.current
    if (!chatId) {
      setRuntimeError('no chat record yet — send one message first')
      return false
    }
    setRuntimeBusy(true)
    setRuntimeError('')
    try {
      const current = chatsRef.current.find(c => c.id === chatId)
      const res = await api.patchChat(projectId, chatId, {
        ...patch,
        expected_revision: current?.runtime_revision ?? 0,
      })
      setChats(prev => prev.map(c => (c.id === chatId ? res.chat : c)))
      // A provider crossing starts a NEW thread on the other engine — its history store is
      // a different one (each provider keeps its own resume id) and no handoff summary is built yet
      // (spec-092 P2). Say so in the feed: an engine answering as if the chat began now,
      // with no marker, reads as a healthy continuation, which is the worse failure.
      if (crossing && crossing.from !== crossing.to) {
        setMessages(prev => [...prev, {
          id: nextId(),
          role: 'runtime' as const,
          text: '',
          tools: [],
          streaming: false,
          ts: Date.now(),
          runtime: {
            from: crossing.from,
            to: crossing.to,
            // A PROVIDER crossing changes which store holds the history (session_id vs
            // per-provider resume id), so the other engine starts cold. A BACKEND switch keeps the
            // same harness and the same session — different endpoint, same thread — so
            // claiming "new thread" there would be a lie in the other direction.
            crossed: crossing.newThread,
            carried: false,
            unreplayed: crossing.newThread
              ? prev.filter(m => m.role === 'user' || m.role === 'assistant').length
              : 0,
          },
        }])
      }
      return true
    } catch (e) {
      const err = e as { status?: number; body?: { error?: string; busy?: boolean; backend_unavailable?: boolean } }
      const refused = refusalReason(e)
      if (err.status === 409 && err.body?.busy) {
        setRuntimeError('a turn is still running — switch once it finishes')
      } else if (err.status === 409 && err.body?.backend_unavailable) {
        setRuntimeError(err.body.error || 'that backend is not answering right now')
      } else if (refused) {
        // A deliberate refusal (the Grok privacy gate, a project pinned to a backend): the
        // server's own sentence. Retrying or reloading would not change the answer.
        // Also on the chat's error banner: a provider switch is confirmed in a dialog that has
        // closed by now, and the pill dropdown (where runtimeError lives) is only open while
        // hovered — without this the refusal was invisible and the pick looked like a no-op.
        setRuntimeError(refused)
        setError(refused)
      } else if (err.status === 409) {
        // Stale revision: another tab (or this one, before a reload) already moved the chat.
        // Refetch rather than retrying blind — the operator's next pick must start from the
        // state that actually won.
        setRuntimeError('this chat was changed elsewhere — reloaded, try again')
        api.chats(projectId).then(r => setChats(r.chats)).catch(() => {})
      } else {
        setRuntimeError(err.body?.error || 'could not switch the runtime')
      }
      return false
    } finally {
      setRuntimeBusy(false)
    }
  }, [projectId])

  const handleRuntimeChange = useCallback((choice: RuntimeChoice) => {
    const prevProvider = activeProviderRef.current
    const prevBackend = activeBackendRef.current
    const prevLabel = activeRuntimeLabelRef.current
    // A provider OR backend change carries a model with it: the server validates the
    // resulting state, and a cloud alias left on the local endpoint (or a Claude alias on a
    // Codex chat) is rejected as an invalid combination.
    // `provider` rides only when it CHANGES. The server validates the resulting state, and a
    // patch that names a provider on a chat with no model pin of its own (every project's
    // seeded "Main" chat) is refused as "leaves no model" — so re-sending the unchanged
    // provider made account picks and Follow-default fail on the most common chat shape.
    const patch: RuntimePatch =
      { account: choice.account, codex_account: choice.row?.codexAccount ?? null, backend: choice.backend }
    if (choice.provider !== prevProvider) patch.provider = choice.provider
    if (choice.provider !== prevProvider || choice.backend !== prevBackend) {
      patch.model = choice.defaultModel ?? null
    }
    // spec-092: clear ask-mode BEFORE the switch lands when the runtime being switched TO
    // cannot honour it — otherwise the next send carries a flag that runtime has no hook for
    // and is refused (409), with the toggle sitting in a greyed row. Read from the registry,
    // not from a provider name: the rule is "no ask_mode capability", not "is Codex".
    const targetCaps = providerRegistryRef.current
      .find(p => p.provider === choice.provider)?.capabilities
    if (targetCaps && !targetCaps.ask_mode && askModeRef.current) handleAskModeChange(false)
    const current = chatsRef.current.find(c => c.id === effectiveChatIdRef.current)
    const previousAccount = current?.codex_thread_account || current?.codex_account || defaultCodexAccount(providerRegistryRef.current)
    const newThread = choice.provider !== prevProvider || !!(current?.codex_thread_id &&
      choice.row?.codexAccount && choice.row.codexAccount !== previousAccount)
    if (!newThread) {
      // Same engine, same history store — nothing to hand over.
      void applyRuntimePatch(patch, { from: prevLabel, to: choice.label, newThread })
      return
    }
    // Build the block first and show it. Failing to build one must NOT block the switch —
    // the operator asked to move engines, not to write a document.
    setHandoffBusy(true)
    setRuntimeError('')
    const chatId = effectiveChatIdRef.current
    const convo = messagesRef.current
      .filter(m => m.role === 'user' || m.role === 'assistant')
      .slice(-60)
      .map(m => ({ role: m.role, text: m.text, tools: m.tools }))
    api.chatHandoff(projectId, chatId, {
      messages: convo, from_label: prevLabel, to_label: choice.label,
    }).then(res => {
      setHandoffDraft({
        choice, from: prevLabel, text: res.handoff.text,
        constraints: res.handoff.constraints, files: res.handoff.files,
        unreplayed: res.handoff.unreplayed,
      })
    }).catch(() => {
      setHandoffDraft({
        choice, from: prevLabel, text: '',
        constraints: [], files: [], unreplayed: 0,
      })
    }).finally(() => setHandoffBusy(false))
  }, [applyRuntimePatch, projectId]) // eslint-disable-line react-hooks/exhaustive-deps -- reads live refs

  /** spec-092 P2: commit the crossing. The runtime PATCH lands FIRST and the handoff is armed
   *  after it: arming first would leave a block attached to a chat whose switch then failed,
   *  and that block would be delivered to the engine it was written FOR — the opposite of the
   *  point. A failed arm degrades to a plain switch, which the strip then reports honestly. */
  const confirmRuntimeSwitch = useCallback(async (carry: boolean) => {
    const draft = handoffDraft
    if (!draft) return
    setHandoffDraft(null)
    const choice = draft.choice
    const patch: RuntimePatch =
      { account: choice.account, backend: choice.backend, codex_account: choice.row?.codexAccount ?? null }
    if (choice.provider !== activeProviderRef.current) {
      patch.provider = choice.provider
      patch.model = choice.defaultModel ?? null
    }
    const targetCaps = providerRegistryRef.current
      .find(p => p.provider === choice.provider)?.capabilities
    if (targetCaps && !targetCaps.ask_mode && askModeRef.current) handleAskModeChange(false)
    const ok = await applyRuntimePatch(patch)
    if (!ok) return
    let carried = false
    if (carry && draft.text.trim()) {
      try {
        await api.chatHandoff(projectId, effectiveChatIdRef.current, {
          messages: [], from_label: draft.from, to_label: choice.label,
          commit: true, text: draft.text,
        })
        carried = true
      } catch {
        setRuntimeError('switched, but the handoff could not be armed — the new engine starts cold')
      }
    }
    setMessages(prev => [...prev, {
      id: nextId(), role: 'runtime' as const, text: '', tools: [], streaming: false,
      ts: Date.now(),
      runtime: {
        from: draft.from, to: choice.label, crossed: true, carried,
        unreplayed: carried ? draft.unreplayed
          : prev.filter(m => m.role === 'user' || m.role === 'assistant').length,
      },
    }])
  }, [handoffDraft, applyRuntimePatch, projectId]) // eslint-disable-line react-hooks/exhaustive-deps -- reads live refs

  // ─── spec-093: follow-default + publishing this chat to the shared pill ─────
  const runtimeChoicesRef = useRef<RuntimeChoice[]>([])
  useEffect(() => { runtimeChoicesRef.current = runtimeChoices }, [runtimeChoices])
  const inheritedKeyRef = useRef<string>('')
  useEffect(() => { inheritedKeyRef.current = inheritedKey }, [inheritedKey])
  const projectBackendPinRef = useRef<string>('')
  useEffect(() => { projectBackendPinRef.current = projectBackendPin }, [projectBackendPin])
  const handleRuntimeChangeRef = useRef(handleRuntimeChange)
  useEffect(() => { handleRuntimeChangeRef.current = handleRuntimeChange }, [handleRuntimeChange])

  /** Drop this chat's own pin so it follows the project/global default again. Before this a
   *  chat picked once could never be un-picked: every row sends an explicit id, so a chat
   *  pinned to Main kept spending Main after the operator moved everything to work. The only
   *  place `account: null` (= inherit) is sent on purpose. */
  const handleFollowDefault = useCallback(() => {
    const inherited = inheritedKeyRef.current
    const base = runtimeChoicesRef.current.find(c => c.key === inherited)
    handleRuntimeChangeRef.current({
      key: inherited,
      label: base ? `${base.label} (default)` : 'default',
      provider: 'claude',
      account: null,
      // A backend-pinned project refuses any chat whose backend differs from the pin, so
      // "default" there IS the pinned backend; everywhere else it is the cloud endpoint.
      backend: projectBackendPinRef.current,
      available: true,
      defaultModel: base?.defaultModel,
    })
  }, [])

  const handlePickRuntimeKey = useCallback((key: string) => {
    const choice = runtimeChoicesRef.current.find(c => c.key === key)
    if (choice && choice.available) handleRuntimeChangeRef.current(choice)
  }, [])

  // ONE answer to "can the runtime change right now", shared by the pill and the model menu:
  // a switch mid-turn is refused server-side (409 busy), so both surfaces go inert together.
  const runtimeLocked = runtimeBusy || handoffBusy || streaming || !!run || !!handoffDraft
  // The visible chat announces its runtime so the top-bar pill (outside this component) shows
  // and switches THIS chat instead of the global account. Only the active project's ChatTab
  // publishes; the slot is withdrawn when it goes inactive or unmounts.
  // Instance-unique: two ChatTabs for one chat can overlap for a commit (the 768 px layout
  // swap), and a chat-scoped owner let the outgoing twin's cleanup wipe the live one's slot.
  const instanceIdRef = useRef(Math.random().toString(36).slice(2, 10))
  const publishOwner = `${projectId}:${effectiveChatId}:${instanceIdRef.current}`
  const publishOwnerRef = useRef(publishOwner)
  useEffect(() => { publishOwnerRef.current = publishOwner }, [publishOwner])
  // A free-chat split shows two chats at once; the pill follows the one last touched.
  const claimPill = useCallback(() => claimCurrentChat(publishOwnerRef.current), [])
  useEffect(() => {
    if (!isActive || !effectiveChatId) return
    publishCurrentChat({
      owner: publishOwner,
      projectName: project.name,
      chatName: activeChat?.name || '',
      runtimeKey: activeRuntimeKey,
      inheritedKey,
      pinned: activeChatPinned,
      followsCodexDefault: !!activeRuntimeChoice?.row?.codexAccount && !activeChat?.codex_account,
      projectAccount: project.account || null,
      projectBackend: projectBackendPin,
      busy: runtimeLocked,
      error: runtimeError,
      pick: handlePickRuntimeKey,
      followDefault: handleFollowDefault,
    })
  }, [isActive, effectiveChatId, publishOwner, project.name, activeChat?.name, activeRuntimeKey,
      inheritedKey, activeChatPinned, activeRuntimeChoice, activeChat?.codex_account, project.account, projectBackendPin, runtimeLocked,
      runtimeError, handlePickRuntimeKey, handleFollowDefault])
  useEffect(() => {
    if (!isActive) return
    return () => clearCurrentChat(publishOwner)
  }, [isActive, publishOwner])

  // The model is a PER-CHAT pin now (spec-092), not the project default it used to write.
  // A chat that has never pinned one keeps following the project's model (Settings) — this
  // only freezes the chat the operator actually picked in.
  const handleModelChange = useCallback(async (m: ModelKey) => {
    if (m === activeModelRef.current) return
    setChangingModel(true)
    try {
      await applyRuntimePatch({ model: m })
    } finally {
      setChangingModel(false)
    }
  }, [applyRuntimePatch])

  // spec-089 §5: local run-state teardown shared by stopStream (full Stop) and sendUrgent
  // (interrupt + head-of-queue) — everything EXCEPT the server-side queue clear, which stays
  // stopStream-only: an urgent send must preserve whatever else is already queued, only
  // cutting in ahead of it, not wipe it out.
  const resetLocalRunState = useCallback(() => {
    // Tear the run state down HERE instead of leaning on sendMessage's finally: that finally
    // only exists while this tab still owns the SSE stream. Once the stream drops (the server
    // logs "client disconnected, task continues in background") the turn is adopted by the
    // /live poll, `run` is set with source:'card', and the Stop button stays visible via
    // `busy = !!run || streaming` — but aborting a dead controller clears nothing, so the
    // indicator lingers until the next 5s poll.
    setStreaming(false)
    // Sync the ref now; the useEffect mirroring `streaming` only runs after render, and the
    // /live poll skips itself while streamingRef is true.
    streamingRef.current = false
    setRun(null)
    setServerStartedAt(null)
    setSubagents([])
    seenSubagentKeysRef.current = new Set()
    busActiveRef.current = false
    setMessages(prev => finalizeStreaming(prev))
    // spec-080 C6: /stop cancels a parked plan approval server-side (CancelledError →
    // resolve cancelled), but that lands as an async bus event — clear the card
    // optimistically so the composer never shows a stale approval over an idle chat.
    setPlanPrompt(null)
    setPlanRejecting(false)
  }, [])

  async function stopStream() {
    try {
      await api.stopChat(projectId)
    } catch {
      // non-critical
    }
    abortRef.current?.abort()
    resetLocalRunState()
    // Clear server-side queue entries (fire-and-forget per item)
    setQueueItems(prev => {
      prev.forEach(item => api.chatQueueDelete(projectId, item.id).catch(() => {}))
      return []
    })
    setQueueEditId(null)
  }

  // spec-089 §5: interrupt-and-send for a local CLI command (/goal, /clear, /compact, /model,
  // /effort, /mcp) typed while a turn is active. These only take effect at a turn boundary —
  // steer-injection weaves into the CLI's own turn, not a boundary, and the ordinary queue
  // waits behind the current turn AND everything already queued — so a Stop-hook loop (/goal)
  // can leave the command sitting for as long as the loop runs. This interrupts the running
  // turn (server-side: same effect as Stop) and enqueues at the HEAD of the queue instead,
  // preserving whatever else was already queued behind it.
  async function sendUrgent(cmdText: string) {
    const text = cmdText.trim()
    if (!text || !isLocalCliCommand(text)) return
    const readyFiles = attachments.filter(a => a.path)
    const filePaths = readyFiles.map(a => `attached file: ${a.path}`)
    const fullText = filePaths.length > 0 ? `${text}\n\n${filePaths.join('\n')}` : text
    const msgId = `m-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
    setInput('')
    setAttachments([])
    setUrgentDismissedText(null)
    applyGoalCommand(text)
    abortRef.current?.abort()
    resetLocalRunState()
    try {
      const res = await api.chatSteer(projectId, fullText, effectiveChatId || undefined, msgId, true)
      const item = res.item
      if (item) setQueueItems(prev => [...prev, item])
      // Mirror the ordinary steer-fallback bubble (see sendMessage's `!res.steered && res.item`
      // branch): render it as queued, not as a normal sent message — it is genuinely sitting
      // at the head of the queue, not running yet.
      setMessages(prev => {
        const fin = finalizeStreaming(prev)
        const last = fin[fin.length - 1]
        if (last && last.role === 'user' && last.text === fullText) return fin
        return [...fin, { ...makeUserMsg(fullText), queued: true }]
      })
    } catch {
      setError(t['chat.send_failed'])
    }
  }

  // A Claude chat compacts IN PLACE: the CLI's own `/compact` keeps the session and writes the
  // summary with the working model over the whole context. Measured 2026-12-19 on five real
  // compaction points, it kept 92% of the facts the next turns needed against 69% for a new
  // session seeded with our handoff digest — the digest stays for switching engines.
  function handleCompactNow() {
    setResetModalOpen(false)
    void sendMessage('/compact', { bare: true })
  }

  // Shared reset handler — called after the unified confirm modal resolves.
  // spec-042: accepts handoff flag forwarded to POST /api/projects/{id}/rotate {handoff}.
  // handoff=true  → backend builds a cheap haiku summary seeded into the next session.
  // handoff=false → blank reset (prior behaviour).
  async function handleRotate(handoff: boolean) {
    setResetModalOpen(false)
    setRotating(true)
    setRotatingKind(handoff ? 'handoff' : 'blank')
    // Immediately clear the stale session view so the UI is visibly responsive.
    clearFeed()
    setContextTokens(0)
    setPrevContextTokens(null)
    try {
      const data = await api.rotate(projectId, handoff)
      if (data.reset) {
        // Backend confirmed a real eviction and fresh session start.
        // Keep contextTokens(0) set optimistically above; also clear cost-signal state.
        setPrevContextTokens(null)
        setContextWarnFromBackend(false)
        setWarnDismissedAtTokens(null)
        setLastCacheHitPct(null)
        setLastFreshTokens(null)
        const toastMsg = handoff
          ? 'New session — prior context will be handed off'
          : t['chat.reset_done']
        setRotateToast(toastMsg)
        // The backend just cleared the active chat's session_id in chats.json. Mirror it in
        // client state AND update the ref SYNCHRONOUSLY so the hydrate below reads the now-empty
        // session — not the stale OLD session_id still sitting in `chats`. Hydrating with the old
        // id reloads the previous transcript, which makes `messages` non-empty and suppresses the
        // handoff summary card (it renders only when messages.length === 0). The operator then
        // sees the prior conversation and the carried-over summary appears "lost".
        activeSessionIdRef.current = null
        setChats(prev => prev.map(c => c.id === effectiveChatId ? { ...c, session_id: null } : c))
        // Relabel the session selector immediately (don't wait for the session_rotated bus event).
        setSessionReloadKey(k => k + 1)
        // Spec-043 C: drive the counter from the backend so the displayed value reflects
        // the actual (now-empty) new session rather than a client-side assumption.
        // One-shot fire-and-forget; rotCancelled is a local flag captured by the closure
        // (no cleanup needed — rotate is a singular non-repeating action per session).

        let _rotCancelled = false
        hydrateFromServer(() => _rotCancelled)
      } else {
        // reset:false — no active session was present.
        setRotateToast(t['chat.reset_no_session'])
      }
    } catch (e: unknown) {
      const reason = e instanceof Error ? e.message : String(e)
      setRotateToast(t['chat.reset_failed'].replace('{reason}', reason))
      // Restore history so the user can see the pre-reset messages again.
      let cancelled = false
      hydrateFromServer(() => cancelled)
    } finally {
      setRotating(false)
      setRotatingKind(null)
      setTimeout(() => setRotateToast(null), 5000)
    }
  }

  // ─── Spec-037: chat tab handlers ─────────────────────────────────────────

  async function handleSwitchChat(chatId: string) {
    // Switching mid-stream is safe: the server keeps the turn running when our SSE drops
    // (api_project_chat is disconnect-resilient), every bus event carries chat_id, and coming
    // back replays the live buffer. The old `|| streaming` guard only trapped the operator.
    if (chatId === activeChatId) return
    // Clear the background marker for the chat we are opening — we are about to look at it.
    setChatActivity(prev => {
      if (!(chatId in prev)) return prev
      const next = { ...prev }
      delete next[chatId]
      return next
    })
    try {
      const res = await api.patchChat(projectId, chatId, { active: true })
      setActiveChatId(res.active)
      setChats(prev => prev.map(c => c.id === res.chat.id ? res.chat : c))
    } catch { /* non-critical */ }
  }

  function handleCreateChat() {
    const claude = providerRegistry.find(p => p.provider === 'claude')
    setNewChatProvider('claude')
    setNewChatModel(claude?.models[0]?.value || project.model)
    setNewChatName('')
    setNewChatError('')
    setNewChatOpen(true)
  }

  async function confirmCreateChat() {
    try {
      const newChat = await api.createChat(projectId, {
        name: newChatName.trim() || undefined,
        provider: newChatProvider,
        model: newChatModel || undefined,
      })
      setChats(prev => [...prev, newChat])
      // Switch to newly created chat
      const res = await api.patchChat(projectId, newChat.id, { active: true })
      setActiveChatId(res.active)
      setNewChatOpen(false)
    } catch (e) {
      // A create the server refused (the Grok privacy gate) must say so: closing the dialog or
      // staying silent reads as "nothing happened".
      setNewChatError(refusalReason(e) ?? apiErrorMessage(e))
    }
  }

  async function handleDeleteChat(chatId: string) {
    if (chats.length <= 1) return
    try {
      const res = await api.deleteChat(projectId, chatId)
      setChats(prev => prev.filter(c => c.id !== chatId))
      setActiveChatId(res.active)
    } catch { /* non-critical */ }
  }

  async function handleRenameChat(chatId: string, newName: string) {
    const name = newName.trim()
    if (!name) return
    try {
      const res = await api.patchChat(projectId, chatId, { name })
      setChats(prev => prev.map(c => c.id === chatId ? res.chat : c))
    } catch { /* non-critical */ }
    setRenamingChatId(null)
  }

  // Option picker: only the LAST assistant message in the transcript gets an interactive
  // picker; older ones render as static (already-answered or stale). Hoisted out of the
  // render loop below — it no longer needs recomputing once per fragment.
  // What the feed renders: scroll-back pages, then the hydrated window (+ live turn). Indexes in
  // the render loop below are positions in THIS array.
  const feedMessages = useMemo(
    () => (olderMsgs.length ? [...olderMsgs, ...messages] : messages), [olderMsgs, messages])
  const lastAssistantIdx = feedMessages.reduceRight(
    (found, m, i) => (found === -1 && m.role === 'assistant' ? i : found),
    -1,
  )

  /**
   * Renders one message fragment's content: tool call(s), text/options/attachments, the
   * error card, and the per-turn metrics footer (assistant only). `idx` is the fragment's
   * own index in `messages` (needed for the option-picker "is this the live one" + the
   * forward scan that detects an already-answered picker).
   *
   * Shared by the plain user-message path and the assistant turn-grouping renderer below:
   * one agent turn can alternate prose/tool-calls into several adjacent ChatMessage
   * fragments, which now render inside a single container with one meta-row instead of
   * a separate bubble+meta per fragment (operator: unreadable when a turn splits often).
   */
  function renderFragmentContent(msg: ChatMessage, idx: number) {
    const isLastAssistant = msg.role === 'assistant' && idx === lastAssistantIdx
    const layout = msg.text ? layoutMessage(msg.text, msg.role, msg.streaming, projectId) : null
    const pickerOptions = layout?.options ?? null
    // Durable "already answered" signal for the picker: if a later user message matches
    // one of the options, this block was already chosen (see OptionPicker usage above).
    const answeredOptValue: string | null = pickerOptions
      ? (() => {
          const vals = new Set(pickerOptions.map(o => o.value.trim()))
          for (let j = idx + 1; j < feedMessages.length; j++) {
            const mj = feedMessages[j]
            if (mj.role === 'user' && vals.has((mj.text || '').trim())) return (mj.text || '').trim()
          }
          return null
        })()
      : null

    return (
      <>
        {msg.tools.length === 1 && (
          <div className="chat-tools">
            <ToolBlock tool={msg.tools[0]} />
          </div>
        )}
        {msg.tools.length > 1 && (
          <ToolGroup
            tools={msg.tools}
            expanded={expandedToolGroups.has(msg.id)}
            onToggle={() => toggleToolGroup(msg.id)}
            liveTool={msg.streaming ? msg.tools[msg.tools.length - 1] : null}
          />
        )}
        {/* Body, then the file cards pulled out of its `attached file:` lines, then the
            trailing ```options picker — any of the three may be absent. */}
        {layout?.body && (
          <div className={`chat-msg-body markdown-wrap${msg.note ? ' chat-msg-note' : ''}`}>
            <ChatMarkdown text={layout.body} />
          </div>
        )}
        {layout && layout.files.length > 0 && (
          <div className="chat-msg-attachments">
            {layout.files.map((f, i) => (
              f.kind === 'file'
                ? <a key={i} className="chat-att-file chat-att-download" href={f.url}
                     download={f.name} target="_blank" rel="noopener noreferrer"
                     title={`Download ${f.name}`}>
                    <span aria-hidden="true">📎</span>
                    <span className="chat-att-name">{f.name}</span>
                    <span className="chat-att-dl" aria-hidden="true">⤓</span>
                  </a>
                : <ChatImage key={i} src={f.url} alt={f.name} />
            ))}
          </div>
        )}
        {pickerOptions && (
          <OptionPicker
            options={pickerOptions}
            isActive={isLastAssistant && !run}
            onSelect={(value) => sendMessage(value)}
            answeredValue={answeredOptValue}
          />
        )}
        {msg.error && (() => {
          // Spec-039: detect 200K context-wall errors and render a prominent card
          // with a one-click reset button.
          //
          // Detection condition: the error string contains any of the Anthropic API
          // error codes for context overflow. The CLI forwards the API error text
          // as `str(exc)`, which includes the error_code and message:
          //   - "prompt_too_long" — official API error code
          //   - "prompt is too long" — human-readable message variant
          //   - "context_length_exceeded" — alternative code seen on some models
          // Secondary heuristic: context ≥ 195K at the time of error (catches cases
          // where the exact string is different but the wall is clearly the cause).
          const errLow = msg.error.toLowerCase()
          const isWallError = (
            errLow.includes('prompt_too_long') ||
            errLow.includes('prompt is too long') ||
            errLow.includes('context_length_exceeded') ||
            (contextTokens != null && contextTokens >= contextWindow * 0.95)
          )
          if (isWallError) {
            return (
              <div style={{
                marginTop: 8, padding: '10px 14px',
                background: 'rgba(239,68,68,0.08)',
                border: '1px solid var(--red)',
                borderRadius: 6, fontSize: 13,
                color: 'var(--red)',
                display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap',
              }}>
                <span style={{ flex: 1, minWidth: 0 }}>
                  🧱 {t['chat.wall_error_msg']}
                </span>
                <button
                  style={{
                    fontSize: 12, padding: '3px 10px',
                    cursor: rotating ? 'wait' : 'pointer',
                    background: 'var(--bg-card)',
                    border: '1px solid var(--red)',
                    borderRadius: 4,
                    color: 'var(--red)',
                    fontWeight: 600, whiteSpace: 'nowrap', flexShrink: 0,
                  }}
                  disabled={rotating || streaming}
                  onClick={() => setResetModalOpen(true)}
                >
                  {rotating ? '…' : t['chat.wall_reset_btn']}
                </button>
              </div>
            )
          }
          if (msg.loginAccount) {
            // Signed-out subscription: fix it in place — the text is back in the composer.
            const acct = msg.loginAccount
            return (
              <div className="chat-msg-error chat-msg-login" data-testid="chat-login-required">
                <span>⚠ {msg.error}</span>
                <button className="chat-msg-login-btn" onClick={() => openAccountLogin(acct)}>
                  Log in
                </button>
              </div>
            )
          }
          return <div className="chat-msg-error">⚠ {msg.error}</div>
        })()}
        {/* Spec-022: per-turn metric footer on assistant messages */}
        {msg.role === 'assistant' && msg.metrics && !msg.streaming && (() => {
          const m = msg.metrics
          const cacheEmoji = m.cache_hit_pct >= CACHE_WARM_PCT
            ? '♨️'
            : m.cache_hit_pct < CACHE_COLD_PCT
            ? '🧊'
            : ''
          const durStr = fmtTurnDuration(m.duration_ms)
          const ptK = m.prompt_tokens >= 1000
            ? `${Math.round(m.prompt_tokens / 1000)}K`
            : `${m.prompt_tokens}`
          const parts: string[] = []
          if (durStr) parts.push(`⏱ ${durStr}`)
          parts.push(`${cacheEmoji ? cacheEmoji + ' ' : ''}cache ${m.cache_hit_pct}%`)
          parts.push(`${ptK}`)
          return (
            <div
              title="Facts from this turn's usage — cache-read is billed ~10%, fresh tokens at full price."
              style={{
                fontSize: 10, marginTop: 4,
                color: 'var(--text2)',
                userSelect: 'none', whiteSpace: 'nowrap', overflow: 'hidden',
                textOverflow: 'ellipsis',
              }}
            >
              {parts.join(' · ')}
            </div>
          )
        })()}
      </>
    )
  }

  return (
    <div className="chat-wrap" onPointerDownCapture={claimPill} onFocusCapture={claimPill}>
      {/* Spec-045: merged toolbar — chat tabs (left) + session controls + right cluster in ONE row.
          Layout: [tab…] [+]  [↺] [◉ session ▾]  ·(auto)·  [▬ ctx] [♨️ cache] [◆ model ▾] [🧠 think] [⟩]
          The ⟩ collapse button renders only when onToggleCollapse is provided (desktop-split). */}
      <div className={`chat-session-bar${isMobile && chromeCollapsed ? ' collapsed' : ''}`}>
        {/* Left: chat tabs inline — shown while SHOW_MULTICHAT_UI is true (see its declaration). */}
        {SHOW_MULTICHAT_UI && (<>
        {chats.map(chat => {
          const isActive = chat.id === activeChatId
          const isRenaming = renamingChatId === chat.id
          return (
            <div
              key={chat.id}
              className={`chat-named-tab${isActive ? ' active' : ''}`}
              onClick={() => { if (!isRenaming) handleSwitchChat(chat.id) }}
              onDoubleClick={e => {
                e.stopPropagation()
                setRenamingChatId(chat.id)
                setRenameValue(chat.name)
              }}
              title={chat.name}
            >
              {isRenaming ? (
                <form
                  style={{ display: 'flex', alignItems: 'center', gap: 3 }}
                  onSubmit={e => { e.preventDefault(); handleRenameChat(chat.id, renameValue) }}
                  onClick={e => e.stopPropagation()}
                >
                  <input
                    autoFocus
                    style={{
                      fontSize: 11, padding: '1px 4px', width: 90,
                      background: 'var(--bg, #111827)', color: 'var(--text, #f9fafb)',
                      border: '1px solid var(--accent)', borderRadius: 3,
                    }}
                    value={renameValue}
                    onChange={e => setRenameValue(e.target.value)}
                    placeholder={t['chat.tabs_rename_placeholder']}
                    onKeyDown={e => { if (e.key === 'Escape') setRenamingChatId(null) }}
                  />
                  <button
                    type="submit"
                    style={{ fontSize: 10, padding: '1px 4px', cursor: 'pointer',
                      background: 'var(--accent)', color: '#fff',
                      border: 'none', borderRadius: 3 }}
                  >{t['chat.tabs_rename_confirm']}</button>
                </form>
              ) : (
                <span className="chat-named-tab-label">
                  {chat.name}
                  {(() => {
                    // spec-093: the tab names the runtime this chat ACTUALLY runs on (same chain
                    // as the pill), not just the engine — "CLAUDE" said nothing about which
                    // subscription paid.
                    const k = effectiveRuntimeKey(chat, project, globalAccount, unusable, codexDefault)
                    const ch = runtimeChoices.find(r => r.key === k)
                    return ch?.row
                      ? <RuntimeTagChip tag={ch.row.tag} className="rt-tag-tab"
                          title={`${ch.label}${chatIsPinned(chat) ? ' — pinned to this chat' : ' — follows the default'}`} />
                      : null
                  })()}
                  {!isActive && chatActivity[chat.id] === 'running' && (
                    <span className="chat-named-tab-dot working" title={t['chat.tabs_working']} />
                  )}
                  {!isActive && chatActivity[chat.id] === 'ready' && (
                    <span className="chat-named-tab-dot ready" title={t['chat.tabs_ready']} />
                  )}
                </span>
              )}
              {/* Close button only on the active tab */}
              {!isRenaming && isActive && (
                <button
                  className="chat-named-tab-close"
                  disabled={chats.length <= 1}
                  title={chats.length <= 1 ? t['chat.tabs_close_last'] : t['chat.tabs_close_aria']}
                  aria-label={t['chat.tabs_close_aria']}
                  onClick={e => {
                    e.stopPropagation()
                    if (chats.length > 1) handleDeleteChat(chat.id)
                  }}
                >×</button>
              )}
            </div>
          )
        })}
        {chats.length > 0 && (
          <button
            className="chat-named-tab-new"
            title={t['chat.tabs_new']}
            aria-label={t['chat.tabs_new_aria']}
            onClick={handleCreateChat}
          >+</button>
        )}
        {/* Separator between tabs and session controls */}
        {chats.length > 0 && <span className="chat-toolbar-sep" />}
        </>)}
        {/* Left group: single reset + session selector, grouped together. */}
        <div className="chat-session-left">
          {(() => {
            // Reset button prominence mirrors the two-tier cost warning:
            // yellow at >= contextWarnAt (300K), red at >= contextWarnRed (500K).
            // Uses absolute cost thresholds, NOT a fraction of the 1M window.
            const realTokens = contextTokens != null && contextTokens > 0
              ? contextTokens
              : estimateTokens(messages)
            const isProminent = realTokens >= contextWarnAt
            const isRed       = realTokens >= contextWarnRed
            // Bigger, labelled reset button (operator: "make it bigger & clearer, there's free space").
            // Shows the full "↺ Reset session" text instead of a bare icon. Escalates to a yellow/red
            // outline as context fills (>=300K / >=500K), same two-tier signal as before.
            const wrapBtnStyle: React.CSSProperties = isProminent
              ? {
                  fontSize: 13, lineHeight: 1, padding: '7px 14px', cursor: rotating ? 'wait' : 'pointer',
                  background: 'var(--bg-card)', border: `1px solid ${isRed ? 'var(--red)' : 'var(--yellow)'}`,
                  borderRadius: 6, whiteSpace: 'nowrap',
                  color: isRed ? 'var(--red)' : 'var(--yellow)',
                  fontWeight: 600,
                }
              : {
                  fontSize: 13, lineHeight: 1, padding: '7px 14px', cursor: rotating ? 'wait' : 'pointer',
                  background: 'var(--bg-card)', border: '1px solid var(--border)',
                  borderRadius: 6, whiteSpace: 'nowrap',
                  color: 'var(--text)', fontWeight: 600,
                }
            return (
              <button
                className="btn btn-sm chat-session-reset"
                style={wrapBtnStyle}
                disabled={rotating || streaming}
                title={t['chat.reset_session_tip']}
                onClick={() => setResetModalOpen(true)}
                aria-label={t['chat.reset_session_btn']}
              >
                {rotating ? `… ${t['chat.reset_session_btn']}` : t['chat.reset_session_btn']}
              </button>
            )
          })()}
          <SessionSelector
            projectId={projectId}
            onSessionChange={handleSessionChange}
            onRequestReset={() => setResetModalOpen(true)}
            reloadSignal={sessionReloadKey}
            onToast={showForgetToast}
          />
        </div>
        {/* Right group: context health + cache badge + model + think + collapse.
            margin-left:auto (on .chat-session-right) pushes it to the right edge. */}
        <div className="chat-session-right">
          {/* Session health — context "used / max" + progress bar + cache badge.
              Desktop only: on mobile this lives in the composer bar (.composer-meta). */}
          {!isMobile && messages.length > 0 && (() => {
            const real = contextTokens != null && contextTokens > 0
            const tokens = real ? contextTokens! : estimateTokens(messages)

            // Token badge color uses the two-tier cost thresholds (absolute, not % of window).
            const tokenColor =
              tokens >= contextWarnRed ? 'var(--red)' :
              tokens >= contextWarnAt  ? 'var(--yellow)' :
              'var(--text2)'

            const fillFrac = Math.min(tokens / contextWindow, 1)
            const barColor =
              fillFrac >= 0.95 ? 'var(--red)' :
              fillFrac >= 0.75 ? 'var(--yellow)' :
              'var(--green)'

            const lastAssistantMetrics = [...messages].reverse().find(
              m => m.role === 'assistant' && m.metrics != null
            )?.metrics

            const utilization = lastAssistantMetrics?.utilization ?? null
            const deltaTokens = real && prevContextTokens != null ? tokens - prevContextTokens : null
            const deltaLabel = deltaTokens != null && deltaTokens !== 0
              ? `${deltaTokens > 0 ? '+' : '−'}${formatTokens(Math.abs(deltaTokens))}`
              : null

            const isCacheRunning = run != null
            let cacheIsWarm = false
            let cacheRemainingSec = 0
            if (isCacheRunning) {
              cacheIsWarm = true
            } else if (lastTurnEndMs !== null) {
              cacheRemainingSec = Math.max(0, (CACHE_TTL_MS - (Date.now() - lastTurnEndMs)) / 1000)
              cacheIsWarm = cacheRemainingSec > 0
            }
            const effectiveCacheHitPct = lastAssistantMetrics?.cache_hit_pct ?? lastCacheHitPct
            if (!isCacheRunning && effectiveCacheHitPct != null && effectiveCacheHitPct < CACHE_COLD_PCT) {
              cacheIsWarm = false
            }
            const hasCacheInfo = lastTurnEndMs !== null || lastCacheHitPct != null || lastAssistantMetrics != null
            const cacheLine = !hasCacheInfo
              ? null
              : isCacheRunning
                ? t['chat.session_bar_cache_running']
                : cacheIsWarm
                  ? t['chat.session_bar_cache_warm']
                      .replace('{remaining}', fmtCountdown(cacheRemainingSec))
                      .replace('{pct}', effectiveCacheHitPct != null ? `${Math.round(effectiveCacheHitPct)}%` : '—')
                  : t['chat.session_bar_cache_cold']

            const tokenTipLines: string[] = [
              real
                ? t['chat.session_bar_tip'].replace('{tokens}', tokens.toLocaleString('en'))
                : t['chat.token_count_rough'],
              t['chat.session_bar_messages'].replace('{n}', messages.length.toLocaleString('en')),
            ]
            if (deltaLabel != null) {
              tokenTipLines.push(t['chat.session_bar_delta'].replace('{delta}', deltaLabel))
            }
            if (cacheLine != null) {
              tokenTipLines.push(cacheLine)
            }
            const effectiveFreshTokens = lastAssistantMetrics?.fresh_tokens ?? lastFreshTokens
            if (effectiveFreshTokens != null && effectiveCacheHitPct != null && effectiveCacheHitPct > 0) {
              const freshK = formatTokens(effectiveFreshTokens)
              const hitPct = Math.round(effectiveCacheHitPct)
              tokenTipLines.push(
                `⚙ Cost: ~${freshK} fresh (×1.0) · ${hitPct}% cached (×0.10) — warm sessions are cheap`
              )
            } else if (effectiveFreshTokens != null && effectiveCacheHitPct === 0) {
              const freshK = formatTokens(effectiveFreshTokens)
              tokenTipLines.push(
                `⚙ Cost: ${freshK} fresh tokens — cache cold, this turn billed at full price`
              )
            }
            if (utilization != null) {
              tokenTipLines.push(t['chat.session_bar_util'].replace('{pct}', String(utilization)))
            }
            const tokenTip = tokenTipLines.join('\n')

            return (
              <span className="chat-session-health" style={{
                display: 'inline-flex', alignItems: 'center', gap: 6,
                fontSize: 12, whiteSpace: 'nowrap', flexShrink: 0,
              }}>
                <span
                  title={tokenTip}
                  style={{
                    display: 'inline-block', width: 40, height: 5,
                    background: 'var(--border, #374151)', borderRadius: 3,
                    overflow: 'hidden', cursor: 'default', flexShrink: 0,
                  }}
                >
                  <span style={{
                    display: 'block', height: '100%',
                    width: `${Math.round(fillFrac * 100)}%`,
                    background: barColor,
                    borderRadius: 3,
                    transition: 'width 0.3s, background 0.3s',
                  }} />
                </span>
                <span style={{ color: tokenColor, cursor: 'default' }} title={tokenTip}>
                  {real ? '' : '~'}{formatTokens(tokens)}
                  <span style={{ color: 'var(--text2)' }}> / {contextMax}</span>
                </span>
                {(lastTurnEndMs !== null || lastCacheHitPct != null || lastAssistantMetrics != null) && (
                  <CacheCountdownBadge
                    lastTurnEndMs={lastTurnEndMs}
                    lastCacheHitPct={lastCacheHitPct}
                    lastAssistantMetrics={lastAssistantMetrics}
                    isRunning={run != null}
                  />
                )}
              </span>
            )
          })()}
          {/* Combined model + thinking pill — desktop top bar (mobile renders the same
              control in the composer bar). One popover to pick both; menu opens downward. */}
          {!isMobile && (
            <ModelThinkButton
              model={activeModel}
              thinkValue={thinkMode}
              disabled={changingModel || streaming}
              onModelChange={m => { handleModelChange(m as ModelKey) }}
              onThinkChange={handleThinkModeChange}
              menuPlacement="down"
              models={activeProviderModels}
              ultracode={ultracode}
              onUltracodeChange={handleUltracodeChange}
              planMode={planMode}
              onPlanModeChange={handlePlanModeChange}
              planLocked={!!planPrompt}
              askMode={askMode}
              onAskModeChange={handleAskModeChange}
              provider={activeProvider}
              reasoningLevels={activeReasoningLevels}
              capabilities={activeCapabilities}
              runtimeTag={activeRuntimeChoice?.row?.tag}
              runtimeLabel={activeRuntimeChoice?.label}
            />
          )}
          {/* Full-screen chat button — hides the left project pane (like a free chat).
              Hidden while the chat is collapsed (nothing to maximize). */}
          {onToggleChatMax && !collapsed && (
            <button
              className={`chat-collapse-btn${chatMax ? ' active' : ''}`}
              onClick={onToggleChatMax}
              title={chatMax ? t['split.restore_chat'] : t['split.maximize_chat']}
              aria-label={chatMax ? t['split.restore_chat'] : t['split.maximize_chat']}
              aria-pressed={chatMax}
            >
              {chatMax ? '⤡' : '⤢'}
            </button>
          )}
          {/* Collapse button — only when onToggleCollapse is provided (desktop-split site). */}
          {onToggleCollapse && !chatMax && (
            <button
              className="chat-collapse-btn"
              onClick={onToggleCollapse}
              title={collapsed ? t['split.expand_chat'] : t['split.collapse_chat']}
              aria-label={collapsed ? t['split.expand_chat'] : t['split.collapse_chat']}
              aria-expanded={!collapsed}
            >
              {collapsed ? '⟨' : '⟩'}
            </button>
          )}
        </div>
      </div>

      <div className="chat-feed" ref={feedRef} onScroll={handleFeedScroll} style={{ position: 'relative' }}>
        {rotating && (
          <div className="chat-empty">
            <div className="chat-status-bar" style={{ justifyContent: 'center', padding: '12px 20px', fontSize: 13 }}>
              <span className="att-spinner" style={{ width: 14, height: 14 }} />
              <span style={{ fontWeight: 500 }}>
                {rotatingKind === 'handoff'
                  ? 'Compressing session & handing off context… this can take up to a minute'
                  : 'Starting a new session…'}
              </span>
            </div>
          </div>
        )}
        {!rotating && feedMessages.length === 0 && !pendingHandoff && (
          <div className="chat-empty">
            <div className="chat-empty-icon">💬</div>
            <p>{t['chat.empty_hint']}<br />{t['chat.empty_session_hint']}</p>
          </div>
        )}

        {loadingOlder && (
          <div className="chat-day-sep chat-older-loading" style={{ margin: 0, justifyContent: 'center' }}>
            <span>{t['chat.loading_older']}</span>
          </div>
        )}
        {feedMessages.map((msg, idx) => {
          if (msg.role === 'session_break' && msg.sessionBreak) {
            return <SessionBreakRow key={msg.id} prev={msg.sessionBreak.prev} />
          }
          if (msg.role === 'compact') {
            return <CompactRow key={msg.id} summary={msg.text} ts={msg.ts} />
          }
          // Model fallback strip — slim system row shown when backend silently degrades the model.
          // Live-only (not replayed from history); disappears on reload.
          if (msg.role === 'model_fallback' && msg.modelFallback) {
            const mf = msg.modelFallback
            // Two distinct failures share one strip: a FAMILY swap (fable answered by opus)
            // and a stale GENERATION under the right family (the "Opus 5 label, 4.8 runs" case).
            const text = (mf.generation && mf.expected)
              ? t['chat.model_stale']
                  .replace('{requested}', mf.requested)
                  .replace('{served}', mf.served)
                  .replace('{expected}', mf.expected)
              : (mf.reason ? t['chat.model_fallback_reason'].replace('{reason}', mf.reason) : t['chat.model_fallback'])
                  .replace('{requested}', mf.requested)
                  .replace('{served}', mf.served)
            return (
              <div key={msg.id} className="chat-board-event chat-board-event-warn">
                <span className="chat-board-event-head">
                  <span className="chat-board-event-icon" aria-hidden="true">⚠</span>
                  <span className="chat-board-event-body">
                    <span className="chat-board-event-title">{text}</span>
                  </span>
                </span>
              </div>
            )
          }
          // spec-092: runtime-switch strip. Live-only, like the model-fallback row above —
          // it records a UI event, not a transcript message, and must not be replayed as if
          // the engine had said it.
          if (msg.role === 'runtime' && msg.runtime) {
            const rt = msg.runtime
            return (
              <div key={msg.id} className="chat-board-event chat-board-event-warn">
                <span className="chat-board-event-head">
                  <span className="chat-board-event-icon" aria-hidden="true">↔</span>
                  <span className="chat-board-event-body">
                    <span className="chat-board-event-title">
                      {rt.from} → {rt.to}
                      {rt.crossed
                        ? ` · new thread · ${rt.carried ? 'handoff passed' : 'NO handoff'}`
                          + (rt.unreplayed > 0 ? ` · ${rt.unreplayed} messages not replayed` : '')
                        : ' · same thread, different endpoint'}
                    </span>
                  </span>
                </span>
              </div>
            )
          }
          // Spec-052: board event pseudo-row — rendered as a slim accent strip, not a chat bubble.
          if (msg.role === 'board' && msg.board) {
            const bEvt = msg.board
            const sevIcon = bEvt.severity === 'error' ? '⚠' : bEvt.severity === 'success' ? '✓' : '•'
            const evIcon = bEvt.event === 'run_start' ? '▶' : bEvt.event === 'run_end' ? '■' : sevIcon
            return (
              <div key={msg.id} className={`chat-board-event chat-board-event-${bEvt.severity}`}>
                <span className="chat-board-event-head">
                  <span className="chat-board-event-icon" aria-hidden="true">{evIcon}</span>
                  <span className="chat-board-event-body">
                    <span className="chat-board-event-title">{bEvt.title}</span>
                    {bEvt.summary && (
                      <span className="chat-board-event-summary">{bEvt.summary}</span>
                    )}
                  </span>
                </span>
                <span className="chat-board-event-actions">
                  {onOpenCard && (
                    <button
                      className="chat-board-event-btn"
                      onClick={() => onOpenCard(bEvt.card_id)}
                    >
                      Open card
                    </button>
                  )}
                  {bEvt.event === 'incident' && (
                    <button
                      className="chat-board-event-btn"
                      onClick={() => setInput(`Investigate and fix incident ${bEvt.card_id}: ${bEvt.title}`)}
                    >
                      Fix
                    </button>
                  )}
                  {/* spec-052 Phase 4c: review loop — accept or reopen a card from chat. */}
                  {bEvt.column_to === 'review' && (
                    <>
                      <button
                        className="chat-board-event-btn"
                        title="Accept — move to Done"
                        onClick={async () => {
                          try { await api.moveTask(project.id, bEvt.card_id, 'done') } catch { /* board refreshes via its own event */ }
                          setMessages(prev => prev.filter(m => m.id !== msg.id))
                        }}
                      >
                        ✓ Done
                      </button>
                      <button
                        className="chat-board-event-btn"
                        title="Commit + push, then move to Done"
                        disabled={syncingCard === bEvt.card_id}
                        onClick={async () => {
                          setSyncingCard(bEvt.card_id)
                          let ok = false
                          try {
                            const r = await api.gitSync(project.id)
                            const bits = [r.committed ? 'committed' : null, r.pushed ? 'pushed' : null].filter(Boolean)
                            setSyncToast(bits.length ? `Synced (${bits.join(' + ')})` : 'Nothing to sync — already up to date')
                            ok = true
                          } catch {
                            setSyncToast('Sync failed — card left in review')
                          } finally {
                            setSyncingCard(null)
                            setTimeout(() => setSyncToast(null), 4000)
                          }
                          if (ok) {
                            try { await api.moveTask(project.id, bEvt.card_id, 'done') } catch { /* board refreshes via its own event */ }
                            setMessages(prev => prev.filter(m => m.id !== msg.id))
                          }
                        }}
                      >
                        {syncingCard === bEvt.card_id ? '⤴ Syncing…' : '⤴ Sync & Done'}
                      </button>
                      <button
                        className="chat-board-event-btn"
                        title="Reopen — send back to Backlog"
                        onClick={async () => {
                          try { await api.moveTask(project.id, bEvt.card_id, 'backlog') } catch { /* ignore */ }
                          setMessages(prev => prev.filter(m => m.id !== msg.id))
                        }}
                      >
                        ↩ Reopen
                      </button>
                    </>
                  )}
                  <button
                    className="chat-board-event-btn chat-board-event-btn-dismiss"
                    onClick={() => setMessages(prev => prev.filter(m => m.id !== msg.id))}
                  >
                    Dismiss
                  </button>
                </span>
              </div>
            )
          }

          // Turn grouping: fold a contiguous run of assistant fragments (the text ⇄
          // tool-call splits within one agent turn) into a SINGLE container with one
          // meta-row at the end, instead of one bubble+meta per split. Only the first
          // fragment of a run renders; the rest were already folded in below and bail
          // out here. A user/board/model_fallback message always ends a run.
          if (msg.role === 'assistant') {
            const isRunStart = idx === 0 || feedMessages[idx - 1].role !== 'assistant'
            if (!isRunStart) return null
            let end = idx
            while (end + 1 < feedMessages.length && feedMessages[end + 1].role === 'assistant') end++
            const groupMsgs = feedMessages.slice(idx, end + 1)
            // Drop fragments that would render nothing (mirrors the old single-message
            // isEmpty skip) — but keep them for the bgRun/timestamp aggregation below.
            const visible: { msg: ChatMessage; fidx: number }[] = []
            groupMsgs.forEach((f, i) => {
              // f.metrics: a turn that ends on a progress note stamps its metrics on the empty
              // bubble the note left open — that fragment has nothing else, but it has the footer.
              if (f.text || f.tools.length > 0 || f.error || f.metrics) visible.push({ msg: f, fidx: idx + i })
            })
            if (visible.length === 0) return null
            const anyBgRun = groupMsgs.some(f => f.bgRun)
            const lastFrag = groupMsgs[groupMsgs.length - 1]
            // Copy button copies every fragment's text, in order, tool-only fragments
            // contribute nothing (their text is '').
            // Progress notes are the turn's running commentary, not its answer — left out.
            const groupCopyText = answerText(groupMsgs)
            // Group timestamp = the last fragment that actually carries one (a trailing
            // tool-only fragment may not have its own ts).
            let groupTs: number | undefined
            for (let j = groupMsgs.length - 1; j >= 0; j--) {
              if (groupMsgs[j].ts != null) { groupTs = groupMsgs[j].ts; break }
            }
            // spec-088: a day separator above the group when it starts a new calendar day
            // (an autonomous run that landed overnight, or the first answer after a long gap).
            const groupStartTs = groupMsgs.find(f => f.ts != null)?.ts
            const groupDayLabel = daySepLabel(feedMessages, idx, groupStartTs)
            // spec-098 P4: "Forget from here" - only on a settled reply of the CURRENT session whose
            // turn the server has a mark for (see lib/forget.forgetAnchorFor).
            const forgetAnchor = canForgetTurn(providerRegistry, activeProvider) && effectiveChatId
              ? forgetAnchorFor(feedMessages, idx, forgetFromMs) : null
            return (
              <React.Fragment key={msg.id}>
              {groupDayLabel && (
                <div className="chat-day-sep"><span>{groupDayLabel}</span></div>
              )}
              <div className={`chat-msg chat-msg-assistant chat-msg-group${anyBgRun ? ' chat-msg-bgrun' : ''}`}>
                {/* spec-063: autonomous background run — happened while the operator was away */}
                {anyBgRun && (
                  <div className="chat-msg-bgrun-tag">🌙 {t['chat.bg_run_label']}</div>
                )}
                {visible.map(({ msg: fmsg, fidx }) => (
                  <React.Fragment key={fmsg.id}>{renderFragmentContent(fmsg, fidx)}</React.Fragment>
                ))}
                {/* One meta-row for the whole turn: timestamp of the last fragment +
                    copy/save acting on the concatenated text of every fragment. */}
                {(groupTs != null || (!lastFrag.streaming && (groupCopyText || forgetAnchor))) && (
                  <div className="msg-meta">
                    {groupTs != null && (
                      <span className="msg-time" title={fmtFullStamp(groupTs)}>
                        {fmtStamp(groupTs)}
                      </span>
                    )}
                    {!lastFrag.streaming && (groupCopyText || forgetAnchor) && (
                      <div className="msg-actions">
                        {groupCopyText && <MsgCopyButton text={groupCopyText} />}
                        {/* spec-052 Phase 4b: save selection / message as a Backlog card */}
                        {groupCopyText && <SaveToBoardButton projectId={project.id} text={groupCopyText} />}
                        {forgetAnchor && (
                          <button
                            className="msg-act-btn msg-act-btn--danger"
                            data-testid="forget-from-here"
                            onClick={() => setForgetTurn({ anchor: forgetAnchor })}
                            title="Forget from here: delete this turn and everything after it"
                            aria-label="Forget from here"
                          >
                            <IconForget />
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
              </React.Fragment>
            )
          }

          // From here on only role === 'user' remains (assistant/board/model_fallback
          // all returned above).
          // Spec-022/033: cold-start divider — gap between prev assistant turn end and this user msg
          const prevMsg = idx > 0 ? feedMessages[idx - 1] : null
          const showColdDivider = (
            msg.ts != null &&
            prevMsg?.ts != null &&
            prevMsg.role !== 'session_break' &&  // a new session starts cold anyway; the marker says so
            (msg.ts - prevMsg.ts) > CACHE_TTL_MS
          )
          // spec-088: full date above the first message of a new calendar day.
          const userDayLabel = daySepLabel(feedMessages, idx, msg.ts)

          return (
            <div key={msg.id}>
              {userDayLabel && (
                <div className="chat-day-sep"><span>{userDayLabel}</span></div>
              )}
              {showColdDivider && msg.ts != null && prevMsg!.ts != null && (
                <div style={{
                  display: 'flex', alignItems: 'center', margin: '8px 0', gap: 8,
                  color: 'var(--text2)', fontSize: 11,
                }}>
                  <div style={{ flex: 1, height: 1, background: 'var(--border, #374151)' }} />
                  <span>⚪ paused {fmtGap(msg.ts - prevMsg!.ts)} · cache cold</span>
                  <div style={{ flex: 1, height: 1, background: 'var(--border, #374151)' }} />
                </div>
              )}
              <div className={`chat-msg chat-msg-${msg.role}${msg.bgRun ? ' chat-msg-bgrun' : ''}`
                + (msg.queued ? ' chat-msg-queued' : '')}>
                {msg.queued && (
                  <span className="chat-msg-queued-badge" title={t['chat.queued_badge_title']}>
                    ⏭ {t['chat.queued_badge']}
                  </span>
                )}
                {renderFragmentContent(msg, idx)}
                {/* Meta row: timestamp (always visible) sits inline with the file-rewind
                    action (hover-revealed). One row, so the time never adds an extra line. */}
                {(msg.ts != null || (msg.uuid && canRewindFiles)) && (
                  <div className="msg-meta">
                    {msg.ts != null && (
                      <span className="msg-time" title={fmtFullStamp(msg.ts)}>
                        {fmtStamp(msg.ts)}
                      </span>
                    )}
                    {/* spec-073: file undo — user messages loaded from history carry the
                        checkpoint uuid; rewind restores files to before this message ran. */}
                    {msg.uuid && canRewindFiles && (!msg.sid || msg.sid === historySessionRef.current) && (
                      <div className="msg-actions">
                        <RewindButton projectId={project.id} messageUuid={msg.uuid} />
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          )
        })}
        {/* The summary the next turn will start from — below whatever earlier session is shown. */}
        {!rotating && messages.length === 0 && pendingHandoff && (
          <div className="chat-handoff-card">
            <div className="chat-handoff-card-header">↩ Carried over from previous session</div>
            <div className="chat-handoff-card-body">{pendingHandoff}</div>
          </div>
        )}

        <div ref={bottomRef} />
        {/* Stick-to-bottom pill: visible only when user has scrolled up and new messages arrive. */}
        {showNewMsgPill && (
          <button
            className="chat-scroll-pill"
            onClick={scrollToBottom}
            aria-label={t['chat.scroll_to_bottom']}
          >
            {t['chat.scroll_to_bottom']}
          </button>
        )}
      </div>

      {error && !messages.some(m => m.error === error) && (
        <div className="error-state chat-error-banner">⚠ {error}</div>
      )}

      <div
        className={`chat-input-area${dragOver ? ' chat-input-drag-over' : ''}`}
        onDragOver={e => { e.preventDefault(); setDragOver(true) }}
        onDragLeave={e => { if (!e.currentTarget.contains(e.relatedTarget as Node)) setDragOver(false) }}
        onDrop={e => { e.preventDefault(); setDragOver(false); addFiles(Array.from(e.dataTransfer.files)) }}
      >
        <input
          ref={fileInputRef} type="file" multiple hidden
          onChange={e => { if (e.target.files) addFiles(e.target.files); e.target.value = '' }}
        />
        {attachments.length > 0 && (
          <div className="chat-attachments">
            {attachments.map(a => {
              // Pick an icon: image types get Image, everything else gets File
              const isImage = /\.(png|jpe?g|gif|webp|svg|bmp|ico)$/i.test(a.name)
              const AttIcon = isImage ? Image : File
              return (
                <div key={a.id} className={`chat-att-chip${a.error ? ' att-error' : a.uploading ? ' att-uploading' : ''}`}>
                  {/* File-type icon */}
                  <span className="att-icon"><AttIcon size={12} /></span>
                  <span className="att-name" title={a.name}>{a.name}</span>
                  {/* Upload progress affordance: spinner while uploading, error icon on failure */}
                  {a.uploading && <span className="att-spinner" aria-label="Uploading…" />}
                  {a.error && <span className="att-err-icon" title={a.error}>⚠</span>}
                  <button className="att-remove" onClick={() => setAttachments(prev => prev.filter(x => x.id !== a.id))} title={t['chat.remove_file']} aria-label={t['chat.remove_file_aria']}>✕</button>
                </div>
              )
            })}
          </div>
        )}
        {dragOver && <div className="chat-drop-hint">📎 Drop files here</div>}
        {/* spec-089 §5: 🎯 goal chip — client-side memory of the operator's last /goal <text>
            send (see goalStorageKey's doc comment for why this can't be server-driven).
            Rendered near the run indicator so the current goal stays visible while working;
            the clear action reuses the same send lanes as typing "/goal clear" by hand. */}
        {goalText && (
          <div className="chat-status-bar" style={{ margin: '0 0 4px 0', justifyContent: 'space-between' }}>
            <span
              style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
              title={t['chat.goal_chip_aria'].replace('{text}', goalText)}
            >
              🎯 {goalText.length > 60 ? `${goalText.slice(0, 60)}…` : goalText}
            </span>
            <button
              style={{
                fontSize: 13, padding: '0 4px', cursor: 'pointer',
                background: 'transparent', border: 'none',
                color: 'var(--text2)', lineHeight: 1, flexShrink: 0,
              }}
              title={t['chat.goal_clear_tip']}
              aria-label={t['chat.goal_clear_aria']}
              onClick={() => {
                // Same "needs an idle CLI" reasoning as any other local CLI command: while a
                // turn is active this must go through the urgent lane, not a plain send.
                if (streaming || run != null) sendUrgent('/goal clear')
                else sendMessage('/goal clear')
              }}
            >
              ✕
            </button>
          </div>
        )}
        {/* Compact run status bar (owns its own tick so the message list doesn't re-render
            every second). Sub-agents fold into its expandable disclosure; Stop is in the composer. */}
        {run && (
          <RunStatusBar
            run={run}
            serverStartedAt={serverStartedAt}
            queueLen={queueItems.length}
            subagents={subagents}
            monitorCount={monitors.filter(m => m.status === 'running').length}
          />
        )}
        {/* Live compaction indicator — shown while native auto-compact is running (can be 30–60s).
            Non-blocking inline row using existing .chat-status-bar + .att-spinner classes. */}
        {isCompacting && !run && (
          <div className="chat-status-bar" style={{ margin: '0 0 4px 0' }}>
            <span className="att-spinner" />
            <span>{t['chat.compacting_inprogress']}</span>
          </div>
        )}
        {/* Card b6f5cc: background-task monitors (shells / Monitor / Workflow tasks). */}
        <MonitorsPanel monitors={monitors} onDismiss={dismissMonitor} projectId={projectId} />
        {showPrompts && (
          <PromptPicker
            onSelect={handlePromptSelect}
            onClose={() => setShowPrompts(false)}
          />
        )}
        {showSkills && (
          <SkillPicker
            projectId={projectId}
            onSelect={handleSkillSelect}
            onClose={() => setShowSkills(false)}
          />
        )}
        {/* Context early-warning banner — shown above the composer when context grows into the
            real re-bill pain-zone. Two-tier thresholds (absolute, decoupled from the 1M window):
            YELLOW at >= CONTEXT_WARN_YELLOW (default 300K), RED at >= CONTEXT_WARN_RED (500K).
            The banner is persistent until dismissed; it re-arms if tokens keep climbing. */}
        {(() => {
          const warnTokens = contextTokens != null && contextTokens > 0
            ? contextTokens
            : estimateTokens(messages)
          // Two-tier absolute cost thresholds from the backend.
          // contextWarnAt  = CONTEXT_WARN_YELLOW (yellow, default 300K)
          // contextWarnRed = CONTEXT_WARN_RED    (red,    default 500K)
          // The banner is about re-billed tokens. A local turn costs nothing and compacts by
          // itself, so there the meter's colour is the whole signal (spec-099 A2).
          if (isLocalChat) return null
          const YELLOW_THRESHOLD = contextWarnAt
          const RED_THRESHOLD    = contextWarnRed
          const isRed    = warnTokens >= RED_THRESHOLD
          const isYellow = warnTokens >= YELLOW_THRESHOLD && !isRed
          // Trigger: backend one-shot flag (first crossing) OR persistent token-count check.
          const shouldWarn = contextWarnFromBackend || isYellow || isRed
          if (!shouldWarn) return null
          // Dismiss gate: the ✕ works in BOTH tiers. Re-arm when tokens climb materially or
          // first cross from yellow into the red tier after being dismissed in yellow.
          if (warnDismissedAtTokens !== null) {
            const grewMaterially = warnTokens >= warnDismissedAtTokens + 20_000
            const newlyRed = isRed && warnDismissedAtTokens < RED_THRESHOLD
            if (!grewMaterially && !newlyRed) return null
          }
          const nK = Math.round(warnTokens / 1000)
          const bannerColor = isRed
            ? 'var(--red)'
            : 'var(--yellow)'
          const bannerBg = isRed
            ? 'rgba(239,68,68,0.08)'
            : 'rgba(234,179,8,0.08)'
          const bannerText = isRed
            ? t['chat.ctx_warn_critical'].replace('{nK}', String(nK))
            : t['chat.ctx_warn_approaching'].replace('{nK}', String(nK))
          return (
            <div style={{
              display: 'flex', alignItems: 'center', gap: 8,
              padding: '6px 10px',
              background: bannerBg,
              border: `1px solid ${bannerColor}`,
              borderRadius: 6,
              fontSize: 12,
              color: bannerColor,
              margin: '4px 0',
              flexShrink: 0,
            }}>
              <span style={{ flex: 1, lineHeight: 1.4 }}>{bannerText}</span>
              <button
                style={{
                  fontSize: 11, padding: '2px 7px', cursor: rotating ? 'wait' : 'pointer',
                  background: 'transparent', border: `1px solid ${bannerColor}`,
                  borderRadius: 4, color: bannerColor, fontWeight: 600, whiteSpace: 'nowrap',
                  flexShrink: 0,
                }}
                disabled={rotating || streaming}
                title={t['chat.reset_session_tip']}
                onClick={() => setResetModalOpen(true)}
              >
                {rotating ? '…' : t['chat.reset_session_btn']}
              </button>
              <button
                style={{
                  fontSize: 13, padding: '0 4px', cursor: 'pointer',
                  background: 'transparent', border: 'none',
                  color: bannerColor, lineHeight: 1, flexShrink: 0,
                }}
                title="Dismiss warning"
                aria-label="Dismiss context warning"
                onClick={() => setWarnDismissedAtTokens(warnTokens)}
              >
                ✕
              </button>
            </div>
          )
        })()}
        {/* Server-backed message queue panel — visible when messages are queued while agent runs.
            Survives page reload via GET /api/projects/{id}/chat/queue hydration on mount.
            Card 87e7cd: deferred (after-reset / scheduled) runs are surfaced in the SAME strip
            as queued messages, instead of hiding behind a small clock+count chip. */}
        {(queueItems.length > 0 || pendingDeferred.length > 0) && (
          <div className="chat-queue-panel">
            {queueItems.length > 0 && (
            <span className="chat-queue-header">
              ⏭ {queueItems.length} <span className="chat-queue-header-label">{t['chat.queue_panel_label']}</span>
            </span>
            )}
            {queueItems.map((item, idx) => (
              <div key={item.id} className="chat-queue-row">
                <span className="chat-queue-idx">{idx + 1}.</span>
                {queueEditId === item.id ? (
                  <>
                    <textarea
                      className="chat-queue-edit-area"
                      value={queueEditText}
                      onChange={e => setQueueEditText(e.target.value)}
                      aria-label={t['chat.queue_item_aria']}
                    />
                    <button
                      className="chat-queue-action-btn chat-queue-save"
                      aria-label={t['chat.queue_save_aria']}
                      onClick={() => {
                        const trimmed = queueEditText.trim()
                        if (!trimmed) return
                        api.chatQueueEdit(projectId, item.id, trimmed)
                          .then(res => {
                            setQueueItems(prev => prev.map(q => q.id === item.id ? res.item : q))
                            setQueueEditId(null)
                          })
                          .catch(() => setQueueEditId(null))
                      }}
                    >{t['chat.queue_save_btn']}</button>
                    <button
                      className="chat-queue-action-btn"
                      aria-label={t['chat.queue_cancel_aria']}
                      onClick={() => setQueueEditId(null)}
                    >{t['chat.queue_cancel_btn']}</button>
                  </>
                ) : (
                  <>
                    <span className="chat-queue-text" aria-label={t['chat.queue_item_aria']}>
                      {item.text}
                    </span>
                    <button
                      className="chat-queue-icon-btn"
                      aria-label={t['chat.queue_edit_aria']}
                      title={t['chat.queue_edit_btn']}
                      onClick={() => { setQueueEditId(item.id); setQueueEditText(item.text) }}
                    ><Pencil size={13} /></button>
                    <button
                      className="chat-queue-icon-btn chat-queue-icon-delete"
                      aria-label={t['chat.queue_delete_aria']}
                      title={t['chat.queue_delete_btn']}
                      onClick={() => {
                        api.chatQueueDelete(projectId, item.id)
                          .then(() => setQueueItems(prev => prev.filter(q => q.id !== item.id)))
                          .catch(() => {/* already gone */})
                        if (queueEditId === item.id) setQueueEditId(null)
                      }}
                    ><Trash2 size={13} /></button>
                  </>
                )}
              </div>
            ))}
            {pendingDeferred.length > 0 && (
              <span className="chat-queue-header">
                ⏳ {pendingDeferred.length} <span className="chat-queue-header-label">{t['chat.defer_panel_label']}</span>
              </span>
            )}
            {(pendingDeferred as Array<Record<string, unknown>>).map(rec => {
              const id = String(rec['id'])
              const fireOnReset = Boolean(rec['fire_on_reset'])
              const fireAt = rec['fire_at'] ? String(rec['fire_at']) : null
              const prompt = String(rec['prompt'] ?? '')
              return (
                <div key={id} className="chat-queue-row">
                  <span
                    className="chat-queue-idx"
                    title={fireOnReset ? t['chat.defer_mode_reset'] : (fireAt ? new Date(fireAt).toLocaleString() : t['chat.defer_mode_time'])}
                  >{fireOnReset ? '↺' : '🕐'}</span>
                  <span className="chat-queue-text" aria-label={t['chat.defer_pending_chip_title']}>
                    {prompt}
                  </span>
                  <button
                    className="chat-queue-icon-btn"
                    aria-label={t['chat.defer_edit']}
                    title={t['chat.defer_edit']}
                    onClick={() => setShowPendingDeferred(true)}
                  ><Pencil size={13} /></button>
                  <button
                    className="chat-queue-icon-btn chat-queue-icon-delete"
                    aria-label={t['chat.defer_pending_cancel']}
                    title={t['chat.defer_pending_cancel']}
                    onClick={() => {
                      api.deferredDelete(id)
                        .then(() => setPendingDeferred(prev => (prev as Array<Record<string, unknown>>).filter(r => String(r['id']) !== id)))
                        .catch(() => {/* already gone */})
                    }}
                  ><Trash2 size={13} /></button>
                </div>
              )
            })}
          </div>
        )}
        {/* spec-051: rate-limit resume prompt — Yes/No + remember, above the composer. */}
        {resumePrompt && (() => {
          const decide = async (decision: 'yes' | 'no') => {
            setResumeBusy(true)
            try { await api.deferredConfirm(resumePrompt.deferredId, { decision, remember: resumeRemember }) }
            catch { /* idempotent — clear anyway */ }
            finally { setResumeBusy(false); setResumePrompt(null); setResumeRemember(false) }
          }
          return (
            <div role="alertdialog" aria-label="Continue after rate limit"
                 style={{ margin: '0 0 8px', padding: '10px 12px', borderRadius: 8,
                          border: '1px solid var(--border)', background: 'var(--bg2)',
                          display: 'flex', flexDirection: 'column', gap: 8 }}>
              <div style={{ fontSize: 13, fontWeight: 500 }}>
                ⏳ Rate limit reached{resumePrompt.resetsAt ? ` — resets ~${resumePrompt.resetsAt}` : ''}.
                {' '}Continue automatically when it resets?
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <button className="btn btn-primary" disabled={resumeBusy} onClick={() => decide('yes')}>Yes</button>
                <button className="btn" disabled={resumeBusy} onClick={() => decide('no')}>No</button>
                <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12,
                                color: 'var(--text3)', marginLeft: 4, cursor: 'pointer' }}>
                  <input type="checkbox" checked={resumeRemember}
                         onChange={e => setResumeRemember(e.target.checked)} />
                  Remember for this project
                </label>
              </div>
            </div>
          )
        })()}
        {/* spec-080: plan-approval card — markdown plan body + Approve / Reject-with-feedback,
            above the composer (same family as the rate-limit prompt; reload-durable via
            refreshPlanPrompt's poll-on-mount of the chat's plan_id pointer). */}
        {planPrompt && (() => {
          const decide = async (decision: 'approve' | 'reject') => {
            setPlanBusy(true)
            try {
              await api.planDecide(projectId, planPrompt.planId,
                { decision, ...(decision === 'reject' && planFeedback.trim() ? { feedback: planFeedback.trim() } : {}) })
              setPlanPrompt(null)
              setPlanRejecting(false)
              setPlanFeedback('')
              if (decision === 'approve') handlePlanModeChange(false)
            } catch { /* idempotent server-side; bus event reconciles */ }
            finally { setPlanBusy(false) }
          }
          return (
            <div role="alertdialog" aria-label={t['chat.plan_card_title']}
                 style={{ margin: '0 0 8px', padding: '10px 12px', borderRadius: 8,
                          border: '1px solid var(--accent, #7aa2f7)', background: 'var(--bg2)',
                          display: 'flex', flexDirection: 'column', gap: 8 }}>
              <div style={{ fontSize: 13, fontWeight: 600 }}>🗺 {t['chat.plan_card_title']}</div>
              <div style={{ maxHeight: '38vh', overflowY: 'auto', fontSize: 13,
                            border: '1px solid var(--border)', borderRadius: 6, padding: '8px 10px' }}>
                {planPrompt.planText
                  ? <ReactMarkdown remarkPlugins={_chatRemarkPlugins} components={_mdComponents}>{planPrompt.planText}</ReactMarkdown>
                  : <em>{t['chat.plan_card_empty']}{planPrompt.planFilePath ? ` (${planPrompt.planFilePath})` : ''}</em>}
              </div>
              {planRejecting && (
                <textarea
                  value={planFeedback}
                  onChange={e => setPlanFeedback(e.target.value)}
                  placeholder={t['chat.plan_feedback_placeholder']}
                  rows={3}
                  style={{ width: '100%', fontSize: 13, borderRadius: 6,
                           border: '1px solid var(--border)', background: 'var(--bg)', padding: '6px 8px' }}
                />
              )}
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                {!planRejecting ? (
                  <>
                    <button className="btn btn-primary" disabled={planBusy}
                            onClick={() => decide('approve')}>✓ {t['chat.plan_approve']}</button>
                    <button className="btn" disabled={planBusy}
                            onClick={() => setPlanRejecting(true)}>✗ {t['chat.plan_reject']}</button>
                  </>
                ) : (
                  <>
                    <button className="btn btn-danger" disabled={planBusy}
                            onClick={() => decide('reject')}>{t['chat.plan_reject_send']}</button>
                    <button className="btn" disabled={planBusy}
                            onClick={() => { setPlanRejecting(false); setPlanFeedback('') }}>{t['chat.plan_reject_cancel']}</button>
                  </>
                )}
              </div>
            </div>
          )
        })()}
        {/* spec-082 A: per-tool approval card — tool name + monospace preview + three
            one-tap actions. Same family as the plan card, reload-durable via
            refreshToolPrompt's poll-on-mount of the chat's decision_id pointer.
            44px hit targets, no hover-only affordance: this is answered from a phone. */}
        {toolPrompt && (() => {
          const decide = async (decision: 'allow' | 'allow_always' | 'deny') => {
            setToolBusy(true)
            try {
              await api.decisionDecide(projectId, toolPrompt.decisionId,
                { decision, ...(decision === 'deny' && toolFeedback.trim() ? { feedback: toolFeedback.trim() } : {}) })
              setToolPrompt(null)
              setToolDenying(false)
              setToolFeedback('')
            } catch { /* idempotent server-side; bus event reconciles */ }
            finally { setToolBusy(false) }
          }
          const btn = { minHeight: 44, paddingLeft: 14, paddingRight: 14 }
          return (
            <div role="alertdialog" aria-label={`${toolPrompt.toolName} ${t['chat.ask_card_title']}`}
                 style={{ margin: '0 0 8px', padding: '10px 12px', borderRadius: 8,
                          border: '1px solid var(--accent, #7aa2f7)', background: 'var(--bg2)',
                          display: 'flex', flexDirection: 'column', gap: 8 }}>
              <div style={{ fontSize: 13, fontWeight: 600 }}>
                🙋 {toolPrompt.toolName} — {t['chat.ask_card_title']}
              </div>
              <pre style={{ margin: 0, maxHeight: '28vh', overflow: 'auto', fontSize: 12,
                            whiteSpace: 'pre-wrap', wordBreak: 'break-word',
                            fontFamily: 'var(--mono, ui-monospace, SFMono-Regular, monospace)',
                            border: '1px solid var(--border)', borderRadius: 6,
                            padding: '8px 10px' }}>{toolPrompt.preview}</pre>
              {toolDenying && (
                <textarea
                  value={toolFeedback}
                  onChange={e => setToolFeedback(e.target.value)}
                  placeholder={t['chat.ask_feedback_placeholder']}
                  rows={2}
                  style={{ width: '100%', fontSize: 13, borderRadius: 6,
                           border: '1px solid var(--border)', background: 'var(--bg)', padding: '6px 8px' }}
                />
              )}
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                {!toolDenying ? (
                  <>
                    <button className="btn btn-primary" style={btn} disabled={toolBusy}
                            onClick={() => decide('allow')}>✓ {t['chat.ask_allow']}</button>
                    <button className="btn" style={btn} disabled={toolBusy}
                            onClick={() => decide('allow_always')}>
                      {t['chat.ask_allow_always']}
                    </button>
                    <button className="btn" style={btn} disabled={toolBusy}
                            onClick={() => setToolDenying(true)}>✗ {t['chat.ask_deny']}</button>
                  </>
                ) : (
                  <>
                    <button className="btn btn-danger" style={btn} disabled={toolBusy}
                            onClick={() => decide('deny')}>{t['chat.ask_deny_send']}</button>
                    <button className="btn" style={btn} disabled={toolBusy}
                            onClick={() => { setToolDenying(false); setToolFeedback('') }}>
                      {t['chat.ask_deny_cancel']}
                    </button>
                  </>
                )}
              </div>
            </div>
          )
        })()}
        {/* Inline "/" skill palette — floats just above the composer while typing a slash-command.
            onMouseDown+preventDefault keeps the textarea focused so the pick lands in the input. */}
        {slashOpen && (
          <div className="slash-menu">
            {slashFiltered.map((s, i) => (
              <button
                key={`${s.section}:${s.name}`}
                type="button"
                className={`slash-item${i === slashIdx ? ' active' : ''}`}
                onMouseEnter={() => setSlashIdx(i)}
                onMouseDown={e => { e.preventDefault(); pickSlash(s.name) }}
                title={s.description}
              >
                <span className="slash-item-name">/{s.name}</span>
                <span className="slash-item-desc">{s.description}</span>
                <span className="slash-item-tag">{s.section}</span>
              </button>
            ))}
          </div>
        )}
        {/* spec-089 §5: local CLI commands (/goal, /clear, /compact, /model, /effort, /mcp)
            only take effect at a turn boundary — a Stop-hook loop (/goal) never yields one
            on its own. Offer interrupt-and-send instead of silently blocking the composer.
            Same visual family as the context-warning banner above (inline styles, yellow
            accent, dismiss ✕). Self-resetting: any edit to the composer, or the turn going
            idle, makes the banner reappear/disappear on its own. */}
        {(streaming || run != null) && isLocalCliCommand(input) && input.trim() !== urgentDismissedText && (() => {
          const trimmed = input.trim()
          const preview = trimmed.length > 40 ? `${trimmed.slice(0, 40)}…` : trimmed
          return (
            <div style={{
              display: 'flex', alignItems: 'center', gap: 8,
              padding: '6px 10px',
              background: 'rgba(234,179,8,0.08)',
              border: '1px solid var(--yellow)',
              borderRadius: 6,
              fontSize: 12,
              color: 'var(--yellow)',
              margin: '4px 0',
              flexShrink: 0,
            }}>
              <span style={{ flex: 1, lineHeight: 1.4 }}>
                {t['chat.urgent_needs_idle'].replace('{cmd}', `\`${preview}\``)}
              </span>
              <button
                style={{
                  fontSize: 11, padding: '2px 7px', cursor: 'pointer',
                  background: 'transparent', border: '1px solid var(--yellow)',
                  borderRadius: 4, color: 'var(--yellow)', fontWeight: 600, whiteSpace: 'nowrap',
                  flexShrink: 0,
                }}
                onClick={() => sendUrgent(input)}
              >
                {t['chat.urgent_stop_send_btn']}
              </button>
              <button
                style={{
                  fontSize: 13, padding: '0 4px', cursor: 'pointer',
                  background: 'transparent', border: 'none',
                  color: 'var(--yellow)', lineHeight: 1, flexShrink: 0,
                }}
                title={t['chat.urgent_dismiss_aria']}
                aria-label={t['chat.urgent_dismiss_aria']}
                onClick={() => setUrgentDismissedText(trimmed)}
              >
                ✕
              </button>
            </div>
          )
        })()}
        {/* Unified composer box: textarea on top, slim bottom bar with icons-left + Send-right */}
        <div className="chat-composer">
          <textarea
            ref={textareaRef}
            className="chat-textarea"
            placeholder={rotating
              ? 'Type a message — it will send when the new session is ready'
              : streaming
              ? t['chat.input_placeholder_busy']
              : isTouchDevice ? t['chat.input_placeholder_touch'] : t['chat.input_placeholder']}
            value={input}
            onChange={e => setInput(e.target.value)}
            onKeyDown={handleKeyDown}
            onPaste={handlePaste}
            rows={2}
          />
          <div className="chat-composer-bar">
            {/* T1: Mobile = single "+" button that opens an upward tools menu.
                Desktop = inline tool icon group (unchanged behavior). */}
            {isMobile ? (
              <div className="chat-toolbar-tools" ref={toolsMenuRef} style={{ position: 'relative' }}>
                <button
                  className={`chat-tool-btn${showToolsMenu ? ' active' : ''}`}
                  onClick={() => setShowToolsMenu(s => !s)}
                  aria-label={t['chat.tools_menu_aria']}
                  title={t['chat.tools_menu_aria']}
                ><Plus size={15} /></button>
                {showToolsMenu && (
                  <div className="composer-tools-menu">
                    {/* Attach file */}
                    <button
                      className="composer-tools-menu-item"
                      onClick={() => { setShowToolsMenu(false); fileInputRef.current?.click() }}
                    ><Paperclip size={14} />{t['chat.tools_menu_attach']}</button>
                    {/* Prompts */}
                    <button
                      className={`composer-tools-menu-item${showPrompts ? ' active' : ''}`}
                      onClick={() => { (document.activeElement as HTMLElement | null)?.blur(); setShowToolsMenu(false); setShowPrompts(s => !s); setShowSkills(false) }}
                    ><ClipboardList size={14} />{t['chat.tools_menu_prompts']}</button>
                    {/* Skills */}
                    <button
                      className={`composer-tools-menu-item${showSkills ? ' active' : ''}`}
                      onClick={() => { (document.activeElement as HTMLElement | null)?.blur(); setShowToolsMenu(false); setShowSkills(s => !s); setShowPrompts(false) }}
                    ><Wrench size={14} />{t['chat.tools_menu_skills']}</button>
                    {/* Defer after reset */}
                    <button
                      className="composer-tools-menu-item"
                      disabled={!input.trim() || deferAfterResetBusy}
                      onClick={() => { handleDeferAfterReset() }}
                    ><Clock size={14} />{t['chat.tools_menu_defer']}</button>
                    {/* Auto-rotate toggle (T3) */}
                    <div className="composer-tools-menu-sep" />
                    <button
                      className={`composer-tools-menu-item composer-tools-menu-toggle${autoRotate ? ' active' : ''}`}
                      onClick={() => { handleAutoRotateChange(!autoRotate) }}
                      title={t['chat.autorotate_hint']}
                    >
                      <span style={{ flex: '1 1 auto', textAlign: 'left' }}>{t['chat.autorotate_toggle'].replace('{at}', formatTokens(contextRotateAt))}</span>
                      <span className="composer-tools-toggle-state">{autoRotate ? 'ON' : 'OFF'}</span>
                    </button>
                    <div className="composer-tools-menu-hint">{t['chat.autorotate_hint']}</div>
                  </div>
                )}
              </div>
            ) : (
              <div className="chat-toolbar-tools">
                <button
                  className="chat-tool-btn"
                  onClick={() => fileInputRef.current?.click()}
                  title={t['chat.attach_file_title']}
                  aria-label={t['chat.attach_file_aria']}
                ><Paperclip size={15} /></button>
                <button
                  className={`chat-tool-btn${showPrompts ? ' active' : ''}`}
                  onClick={() => { setShowPrompts(s => !s); setShowSkills(false) }}
                  title={t['chat.prompts_title']}
                  aria-label={t['chat.prompts_aria']}
                ><ClipboardList size={15} /></button>
                <button
                  className={`chat-tool-btn${showSkills ? ' active' : ''}`}
                  onClick={() => { setShowSkills(s => !s); setShowPrompts(false) }}
                  title={t['chat.skills_title']}
                  aria-label={t['chat.skills_aria']}
                ><Wrench size={15} /></button>
                <button
                  className="chat-tool-btn"
                  disabled={!input.trim() || deferAfterResetBusy}
                  title={t['chat.defer_after_reset_title']}
                  aria-label={t['chat.defer_aria']}
                  onClick={handleDeferAfterReset}
                >{deferAfterResetBusy ? '…' : <Clock size={15} />}</button>
              </div>
            )}
            {/* Card 87e7cd: pending deferred runs now surface in the queue strip above the
                composer (unified with queued messages), not behind a small clock+count chip. */}
            {/* Mobile session-state cluster: context icon + rate-limit + model + think.
                On desktop these live in the top session bar (see !isMobile gates). */}
            {isMobile && (
              <div className="composer-meta">
                {(() => {
                  const real = contextTokens != null && contextTokens > 0
                  const tokens = real ? contextTokens! : estimateTokens(messages)
                  // Color uses two-tier cost thresholds (absolute, not % of window).
                  const color = tokens >= contextWarnRed ? 'var(--red)' : tokens >= contextWarnAt ? 'var(--yellow)' : 'var(--green)'
                  const warm = run != null || (lastTurnEndMs != null && (Date.now() - lastTurnEndMs) < CACHE_TTL_MS)
                  return (
                    <span className="composer-meta-ctx-wrap">
                      <button
                        type="button"
                        className="composer-meta-ctx"
                        style={{ color }}
                        title={`Context ${real ? '' : '~'}${formatTokens(tokens)} / ${contextMax} · cache ${warm ? 'warm' : 'cold'}`}
                        onClick={() => setCtxOpen(o => !o)}
                      >
                        {warm ? <Flame size={15} /> : <Snowflake size={15} />}
                        <span className="composer-meta-ctx-num">{real ? '' : '~'}{formatTokens(tokens)}</span>
                      </button>
                      {ctxOpen && (
                        <div className="composer-meta-popover" onClick={() => setCtxOpen(false)}>
                          <div>Context: {real ? '' : '~'}{formatTokens(tokens)} / {contextMax}</div>
                          <div style={{ color: 'var(--text2)' }}>Cache: {warm ? 'warm' : 'cold'}</div>
                        </div>
                      )}
                    </span>
                  )
                })()}
                <LoadMeter compact />
                <UsageBadge compact />
                <ModelThinkButton
                  model={activeModel}
                  thinkValue={thinkMode}
                  disabled={changingModel || streaming}
                  onModelChange={m => { handleModelChange(m as ModelKey) }}
                  onThinkChange={handleThinkModeChange}
                  models={activeProviderModels}
                  ultracode={ultracode}
                  onUltracodeChange={handleUltracodeChange}
                  planMode={planMode}
                  onPlanModeChange={handlePlanModeChange}
                  planLocked={!!planPrompt}
                  askMode={askMode}
                  onAskModeChange={handleAskModeChange}
                  provider={activeProvider}
                  reasoningLevels={activeReasoningLevels}
                  capabilities={activeCapabilities}
                  runtimeTag={activeRuntimeChoice?.row?.tag}
                  runtimeLabel={activeRuntimeChoice?.label}
                />
              </div>
            )}
            {(() => {
              const busy = !!run || streaming
              const hasContent = input.trim().length > 0 || attachments.filter(a => a.path).length > 0
              // The PRIMARY button never shifts (pinned right by margin-left:auto):
              // running + typed text → Queue, running + empty → Stop, idle → Send.
              // INVARIANT: while a run is active, Stop is ALWAYS on screen. With text in
              // the box it rides as a compact icon LEFT of Queue instead of replacing it.
              // The old rule ("clear the input to expose Stop") left the operator with a
              // running turn, a draft in the composer and no reachable way to interrupt —
              // every send just piled into the queue. Covered by tests/e2e/test_stop_button.py.
              if (busy) {
                const stopBtn = (
                  <button
                    className={`chat-send-btn chat-send-btn-stop${hasContent ? ' chat-send-btn-stop-icon' : ''}`}
                    disabled={rotating}
                    onClick={stopStream}
                    title={t['chat.stop_title']}
                    aria-label={t['chat.stop_aria']}
                  ><Square size={14} />{hasContent ? '' : ` ${t['chat.stop']}`}</button>
                )
                if (!hasContent) return stopBtn
                return (
                  <>
                    {stopBtn}
                    <button
                      className="btn-primary chat-send-btn"
                      disabled={rotating}
                      onClick={() => sendMessage()}
                      title={t['chat.queue_title']}
                    >{t['chat.queue']}</button>
                  </>
                )
              }
              // Idle → Send. Card 38159b: during a restart/handoff, stay enabled and label
              // it "Queue" — the message is held server-side and auto-delivers to the fresh
              // session once rotation completes.
              return (
                <button
                  className="btn-primary chat-send-btn"
                  disabled={!hasContent || !composerReady}
                  onClick={() => sendMessage()}
                  title={rotating ? t['chat.queue_title'] : t['chat.send_title']}
                >{rotating ? t['chat.queue'] : t['chat.send']}</button>
              )
            })()}
          </div>
        </div>
      </div>

      {handoffDraft && (
        <Modal onClose={() => setHandoffDraft(null)}>
          <ModalHead title={`Switch to ${handoffDraft.choice.label}`} onClose={() => setHandoffDraft(null)} />
          <div className="run-modal-body" style={{ display: 'grid', gap: 12 }}>
            <div style={{ fontSize: 12, color: 'var(--text2)' }}>
              {handoffDraft.choice.provider === activeProvider
                ? 'Changing subscriptions starts a new session. Earlier messages stay above the divider.'
                : 'The other provider keeps its own session.'}
              {' '}Review what to carry over, or switch without sending it.
            </div>
            {(handoffDraft.constraints.length > 0 || handoffDraft.files.length > 0) && (
              <div style={{ fontSize: 12, color: 'var(--text2)' }}>
                Carried: {handoffDraft.constraints.length} constraint(s), {handoffDraft.files.length} file(s),
                {' '}{handoffDraft.unreplayed} earlier message(s) NOT replayed.
              </div>
            )}
            <textarea
              className="input"
              style={{ minHeight: 260, fontFamily: 'var(--mono, monospace)', fontSize: 12, lineHeight: 1.45 }}
              value={handoffDraft.text}
              onChange={e => setHandoffDraft(d => (d ? { ...d, text: e.target.value } : d))}
            />
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              <button className="btn-primary" disabled={!handoffDraft.text.trim()}
                      onClick={() => void confirmRuntimeSwitch(true)}>
                Switch and send this
              </button>
              <button className="btn btn-secondary" onClick={() => void confirmRuntimeSwitch(false)}>
                Switch without it
              </button>
              <button className="btn btn-secondary" onClick={() => setHandoffDraft(null)}>Cancel</button>
            </div>
          </div>
        </Modal>
      )}

      {newChatOpen && (
        <Modal onClose={() => setNewChatOpen(false)}>
          <ModalHead title="New agent chat" onClose={() => setNewChatOpen(false)} />
          <div className="run-modal-body" style={{ display: 'grid', gap: 14 }}>
            <div>
              <div style={{ fontSize: 12, color: 'var(--text2)', marginBottom: 6 }}>Provider</div>
              <div className="provider-pick">
                {selectableProviders(providerRegistry).map(provider => {
                  const info = providerRegistry.find(p => p.provider === provider)
                  const why = providerUnavailableReason(provider, info)
                  return (
                    <button key={provider} data-provider={provider}
                      className={`btn btn-sm ${newChatProvider === provider ? 'btn-primary' : 'btn-secondary'}`}
                      disabled={!!why}
                      title={why || `Create a provider-pinned ${providerLabel(provider)} chat`}
                      onClick={() => {
                        setNewChatProvider(provider)
                        setNewChatModel(info?.models.find(m => m.default)?.value || info?.models[0]?.value || '')
                        setNewChatError('')
                      }}>
                      {providerLabel(provider)}
                    </button>
                  )
                })}
              </div>
            </div>
            <label style={{ display: 'grid', gap: 6, fontSize: 12, color: 'var(--text2)' }}>
              Model
              <select className="input" value={newChatModel} onChange={e => setNewChatModel(e.target.value)}>
                {(providerRegistry.find(p => p.provider === newChatProvider)?.models || []).map(model => (
                  <option key={model.value} value={model.value}>{model.label}</option>
                ))}
              </select>
            </label>
            <label style={{ display: 'grid', gap: 6, fontSize: 12, color: 'var(--text2)' }}>
              Name
              <input
                className="input"
                value={newChatName}
                placeholder="e.g. Math — lecture 4"
                maxLength={80}
                onChange={e => setNewChatName(e.target.value)}
                onKeyDown={e => { if (e.key === 'Enter' && newChatModel) { e.preventDefault(); void confirmCreateChat() } }}
              />
            </label>
            <div style={{ fontSize: 12, color: 'var(--text2)' }}>
              This is the chat's starting runtime. You can move it to another engine or
              subscription later from the model menu — a provider change offers a handoff first.
            </div>
            {newChatError && <div className="error-state" role="alert" style={{ maxWidth: 'none' }}>⚠ {newChatError}</div>}
            <button className="btn-primary" onClick={confirmCreateChat} disabled={!newChatModel}>Create chat</button>
          </div>
        </Modal>
      )}

      {/* Deferred Runs Management Modal */}
      {showPendingDeferred && (
        <Modal onClose={() => { setShowPendingDeferred(false); setEditingDeferredId(null) }}>
          <ModalHead
            title={t['chat.defer_manage_title']}
            onClose={() => { setShowPendingDeferred(false); setEditingDeferredId(null) }}
          />
          <div className="run-modal-body">
            {pendingDeferred.length === 0 ? (
              <p style={{ color: 'var(--text-muted)', fontSize: 13, margin: 0 }}>
                {t['chat.defer_pending_no_items']}
              </p>
            ) : (
              <ul className="chat-defer-mgr-list">
                {(pendingDeferred as Array<Record<string, unknown>>).map(rec => {
                  const id = String(rec['id'])
                  const isEditing = editingDeferredId === id
                  const fireOnReset = Boolean(rec['fire_on_reset'])
                  const fireAt = rec['fire_at'] ? String(rec['fire_at']) : null
                  const waitReason = rec['reset_wait_reason'] ? String(rec['reset_wait_reason']) : null
                  const prompt = String(rec['prompt'] ?? '')

                  return (
                    <li key={id} className="chat-defer-mgr-row">
                      {isEditing ? (
                        // Edit mode
                        <div className="chat-defer-mgr-edit">
                          <textarea
                            className="chat-defer-mgr-edit-textarea"
                            value={editDeferredPrompt}
                            onChange={e => setEditDeferredPrompt(e.target.value)}
                            rows={4}
                          />
                          <div style={{ display: 'flex', gap: 6, marginTop: 6 }}>
                            <button
                              className={`btn btn-sm ${editDeferredMode === 'time' ? 'btn-primary' : 'btn-secondary'}`}
                              onClick={() => setEditDeferredMode('time')}
                            >{t['chat.defer_mode_time']}</button>
                            <button
                              className={`btn btn-sm ${editDeferredMode === 'reset' ? 'btn-primary' : 'btn-secondary'}`}
                              onClick={() => setEditDeferredMode('reset')}
                            >{t['chat.defer_mode_reset']}</button>
                          </div>
                          {editDeferredMode === 'time' && (
                            <input
                              type="datetime-local"
                              value={editDeferredDatetime}
                              onChange={e => setEditDeferredDatetime(e.target.value)}
                              style={{ marginTop: 6, width: '100%', fontSize: 13, padding: '5px 7px', borderRadius: 6, border: '1px solid var(--border)', background: 'var(--bg)', color: 'var(--text)', boxSizing: 'border-box' }}
                            />
                          )}
                          <div style={{ display: 'flex', gap: 6, marginTop: 8 }}>
                            <button
                              className="btn btn-sm btn-primary"
                              onClick={async () => {
                                try {
                                  const body: Record<string, unknown> = { prompt: editDeferredPrompt }
                                  if (editDeferredMode === 'reset') {
                                    body['fire_on_reset'] = true
                                  } else {
                                    body['fire_at'] = new Date(editDeferredDatetime).toISOString()
                                  }
                                  await api.deferredUpdate(id, body)
                                  await refreshPendingDeferred()
                                  setEditingDeferredId(null)
                                } catch (e) {
                                  setDeferToast(e instanceof Error ? e.message : String(e))
                                  setTimeout(() => setDeferToast(null), 4000)
                                }
                              }}
                            >Save</button>
                            <button
                              className="btn btn-sm btn-secondary"
                              onClick={() => setEditingDeferredId(null)}
                            >Cancel</button>
                          </div>
                        </div>
                      ) : (
                        // View mode
                        <>
                          <div className="chat-defer-mgr-meta">
                            <span className="chat-defer-mgr-trigger">
                              {fireOnReset
                                ? <>↺ {t['chat.defer_mode_reset']}</>
                                : <>🕐 {fireAt ? new Date(fireAt).toLocaleString() : t['chat.defer_mode_time']}</>
                              }
                            </span>
                            {waitReason === 'usage_unavailable' && (
                              <span className="chat-defer-mgr-badge">
                                {t['chat.defer_waiting_usage']}
                              </span>
                            )}
                          </div>
                          <p className="chat-defer-mgr-prompt">{prompt}</p>
                          <div className="chat-defer-mgr-actions">
                            <button
                              className="btn btn-sm btn-secondary"
                              onClick={() => {
                                setEditingDeferredId(id)
                                setEditDeferredPrompt(prompt)
                                setEditDeferredMode(fireOnReset ? 'reset' : 'time')
                                // Pre-fill datetime-local from existing fire_at (strip seconds+ms for input compat)
                                if (fireAt) {
                                  const d = new Date(fireAt)
                                  const pad = (n: number) => String(n).padStart(2, '0')
                                  setEditDeferredDatetime(
                                    `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
                                  )
                                } else {
                                  setEditDeferredDatetime('')
                                }
                              }}
                            >{t['chat.defer_edit']}</button>
                            <button
                              className="btn btn-sm btn-secondary"
                              title={t['chat.defer_pending_cancel']}
                              onClick={async () => {
                                try {
                                  await api.deferredDelete(id)
                                  await refreshPendingDeferred()
                                } catch (e) {
                                  setDeferToast(e instanceof Error ? e.message : String(e))
                                  setTimeout(() => setDeferToast(null), 4000)
                                }
                              }}
                            >{t['chat.defer_pending_cancel']}</button>
                          </div>
                        </>
                      )}
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        </Modal>
      )}

      {/* Defer toast */}
      {deferToast && (
        <div style={{
          position: 'fixed', bottom: 24, right: 24,
          padding: '10px 18px', background: 'var(--bg-card)',
          border: '1px solid var(--border2)', borderRadius: 8,
          fontSize: 13, zIndex: 9999,
        }}>
          {deferToast}
        </div>
      )}

      {/* spec-042: Unified reset-confirm modal — two choices + cancel.
          Opened by every ↺ entry point (toolbar, wall-error button, context banner). */}
      {resetModalOpen && (
        <Modal onClose={() => setResetModalOpen(false)}>
          <ModalHead title={activeProvider === 'claude' ? t['chat.reset_modal_title_claude'] : 'New session'} onClose={() => setResetModalOpen(false)} />
          <div className="run-modal-body">
            <p style={{ margin: '0 0 16px', fontSize: 13, color: 'var(--text2)', lineHeight: 1.5 }}>
              {activeProvider === 'claude' ? t['chat.reset_modal_lead_claude'] : 'Choose how to start the next session:'}
            </p>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10, marginBottom: 20 }}>
              {activeProvider === 'claude' ? (
                <button
                  className="btn btn-primary"
                  style={{ justifyContent: 'flex-start', textAlign: 'left', padding: '10px 14px' }}
                  onClick={handleCompactNow}
                  // Nothing to compact in a chat with no session yet — and its first prompt gets the
                  // context pack / a handoff prepended, which would turn /compact into plain text.
                  disabled={rotating || streaming || run != null || !activeChat?.session_id}
                  data-testid="reset-modal-compact"
                >
                  <strong>{t['chat.compact_now']}</strong>
                  <span style={{ display: 'block', fontWeight: 400, fontSize: 11, marginTop: 2, opacity: 0.8 }}>
                    {t['chat.compact_now_hint']}
                  </span>
                </button>
              ) : (
                <button
                  className="btn btn-primary"
                  style={{ justifyContent: 'flex-start', textAlign: 'left', padding: '10px 14px' }}
                  onClick={() => handleRotate(true)}
                  disabled={rotating}
                >
                  <strong>New session + handoff</strong>
                  <span style={{ display: 'block', fontWeight: 400, fontSize: 11, marginTop: 2, opacity: 0.8 }}>
                    A summary of the prior session is seeded into the new one.
                  </span>
                </button>
              )}
              <button
                className="btn btn-secondary"
                style={{ justifyContent: 'flex-start', textAlign: 'left', padding: '10px 14px' }}
                onClick={() => handleRotate(false)}
                disabled={rotating}
              >
                <strong>New session (blank)</strong>
                <span style={{ display: 'block', fontWeight: 400, fontSize: 11, marginTop: 2, opacity: 0.8 }}>
                  Fresh start with no prior context carried over.
                </span>
              </button>
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
              <button className="btn btn-secondary" onClick={() => setResetModalOpen(false)}>Cancel</button>
            </div>
          </div>
        </Modal>
      )}

      {/* Spec-021/039: Manual reset toast */}
      {rotateToast && (
        <div style={{
          position: 'fixed', bottom: deferToast ? 72 : 24, right: 24,
          padding: '10px 18px', background: 'var(--bg-card)',
          border: '1px solid var(--border2)', borderRadius: 8,
          fontSize: 13, zIndex: 9999,
        }}>
          ↺ {rotateToast}
        </div>
      )}

      {forgetTurn && effectiveChatId && (
        <ForgetDialog
          projectId={project.id}
          provider={activeProvider}
          sessionId={activeSessionIdRef.current ?? ''}
          turn={{ chatId: effectiveChatId, anchor: forgetTurn.anchor }}
          onClose={() => setForgetTurn(null)}
          onForgotten={res => {
            setForgetTurn(null)
            showForgetToast(forgottenToast(res.forgotten.turns, res.whole_session))
            // Back into the composer: the prompt that started the first forgotten turn.
            setInput(cur => composerAfterForget(res.restored_prompt, cur))
            if (res.whole_session) activeSessionIdRef.current = null
            refetchAfterForget()
          }}
        />
      )}

      {/* spec-098: session deleted / residue-scan result */}
      {forgetToast && (
        <div style={{
          position: 'fixed', bottom: 24, right: 24,
          padding: '10px 18px', background: 'var(--bg-card)',
          border: '1px solid var(--border2)', borderRadius: 8,
          fontSize: 13, zIndex: 9999, maxWidth: 'min(520px, calc(100vw - 48px))',
        }}>
          {forgetToast.main && <div>🗑 {forgetToast.main}</div>}
          {forgetToast.residue && <div>{forgetToast.main ? '' : '🗑 '}{forgetToast.residue}</div>}
        </div>
      )}

      {/* Sync & Done result toast */}
      {syncToast && (
        <div style={{
          position: 'fixed', bottom: rotateToast ? 72 : 24, right: 24,
          padding: '10px 18px', background: 'var(--bg-card)',
          border: '1px solid var(--border2)', borderRadius: 8,
          fontSize: 13, zIndex: 9999,
        }}>
          ⤴ {syncToast}
        </div>
      )}

      {/* Spec-039: Auto-compact toast — one slot, two states:
          - isCompacting=true  → in-progress: spinner + compacting text, neutral border
          - isCompacting=false → done: ✦ + done text, green border (auto-dismisses after 4s) */}
      {compactToast && (
        <div style={{
          position: 'fixed',
          bottom: deferToast ? 120 : rotateToast ? 72 : 24,
          right: 24,
          padding: '10px 18px', background: 'var(--bg-card)',
          border: isCompacting ? '1px solid var(--border2)' : '1px solid var(--green)',
          borderRadius: 8,
          fontSize: 13, zIndex: 9999,
          color: isCompacting ? 'var(--text2)' : 'var(--green)',
          display: 'flex', alignItems: 'center', gap: 8,
        }}>
          {isCompacting
            ? <><span className="att-spinner" />{t['chat.compacting_inprogress']}</>
            : <>✦ {t['chat.compact_toast']}</>
          }
        </div>
      )}
      {/* Auto-rotation toast — session crossed the cost cap and was reset with a handoff. */}
      {autoRotatedToast && (
        <div style={{
          position: 'fixed',
          bottom: deferToast ? 168 : compactToast ? 120 : rotateToast ? 72 : 24,
          right: 24,
          padding: '10px 18px', background: 'var(--bg-card)',
          border: '1px solid var(--blue, var(--border2))',
          borderRadius: 8,
          fontSize: 13, zIndex: 9999,
          color: 'var(--text)',
          display: 'flex', alignItems: 'center', gap: 8,
        }}>
          ↻ {t['chat.auto_rotate_toast']}
        </div>
      )}
    </div>
  )
}
