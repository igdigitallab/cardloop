import { useCallback, useEffect, useRef, useState } from 'react'
import { useBackDismiss } from '../hooks/useBackDismiss'
import { Project, ProjectStructureHealth, SearchNavTarget, TabId } from '../types'
import { api } from '../api'
import { OpenFileContext } from '../lib/openFileContext'
import { ProjectActivityProvider, useOnRunEnd, useProjectActivity } from '../hooks/useProjectActivity'
import { ErrorBoundary } from '../components/ErrorBoundary'
import { Modal } from '../components/Modal'
import { TestResult } from '../types'
import { LogsTab } from '../tabs/LogsTab'
import { BoardTab } from '../tabs/BoardTab'
import { ChatTab } from '../tabs/ChatTab'
import { FilesTab } from '../tabs/FilesTab'
import { MemoryTab } from '../tabs/MemoryTab'
import { TimelineTab } from '../tabs/TimelineTab'
import { SettingsTab } from '../tabs/SettingsTab'
import { SpecsTab } from '../tabs/SpecsTab'
import { BrowserTab } from '../tabs/BrowserTab'
import { AgentsTab } from '../tabs/AgentsTab'
import { t } from '../i18n'
import { useModules } from '../hooks/useModules'
import { useProjectHealthCheck } from '../hooks/useProjectHealthCheck'
import { HealthCheckPill } from '../components/HealthCheckPill'
import { openProjectWindow, popoutKey } from '../lib/popout'

interface Tab {
  id: TabId
  label: string
  disabled?: boolean
}

// secrets tab removed (merged into Settings); overview tab removed (merged into Settings);
// claude-md tab merged into agents (spec-091 Phase 1 follow-up: CLAUDE.md is the main
// agent's own instruction file, editing it belongs next to the rest of the agent roster,
// not in a separate tab) — 8 base tabs. 'agents' is FIRST: it is the main agent's own
// configuration surface, the natural landing tab for a project.
// The 'browser' tab is added dynamically inside the component when the browser module is enabled.
const BASE_TABS: Tab[] = [
  { id: 'agents',    label: t['tab.agents'] },
  { id: 'logs',      label: t['tab.logs'] },
  { id: 'board',     label: t['tab.board'] },
  { id: 'files',     label: t['tab.files'] },
  { id: 'memory',    label: t['tab.memory'] },
  { id: 'timeline',  label: t['tab.timeline'] },
  { id: 'settings',  label: t['tab.settings'] },
  { id: 'specs',     label: t['tab.specs'] },
]

// localStorage keys
const LS_WIDTH    = 'cops.chatWidth'
const LS_COLLAPSED = 'cops.chatCollapsed'
// Full-screen chat: hide the left project pane so the chat fills the width
// (mirror of LS_COLLAPSED, which hides the chat instead). Mutually exclusive.
const LS_CHATMAX = 'cops.chatMax'
// spec-066/mobile: the Browser tab stacks browser+chat; the divider ratio is a
// per-device pref shared across projects (the inner-tab memory is per-project, see mtabKey).
const LS_MSPLIT_PCT = 'cops.mobileBrowserPct'

const CHAT_MIN_PCT = 20
const CHAT_MAX_PCT = 70
const CHAT_DEFAULT_PCT = 45

// Mobile split: the browser (top) pane height as a % of the stacked area.
const MSPLIT_MIN_PCT = 25
const MSPLIT_MAX_PCT = 72
const MSPLIT_DEFAULT_PCT = 42

function readLS(key: string, fallback: number): number {
  try {
    const v = localStorage.getItem(key)
    if (v === null) return fallback
    const n = parseFloat(v)
    return isNaN(n) ? fallback : n
  } catch {
    return fallback
  }
}

function readLSBool(key: string, fallback: boolean): boolean {
  try {
    const v = localStorage.getItem(key)
    if (v === null) return fallback
    return v === 'true'
  } catch {
    return fallback
  }
}

// Per-project mobile view memory: which inner tab a project was last on, so reopening
// it (or relaunching the PWA) restores the spot instead of resetting to Chat.
const mtabKey = (pid: string) => `cops.mtab.${pid}`
function readMobileTab(pid: string): string | null {
  try {
    const v = localStorage.getItem(mtabKey(pid))
    // claude-md merged into agents (spec-091 Phase 1 follow-up) — a value persisted by an
    // older cockpit build must not resolve to a tab id nothing renders any more, which
    // would leave the operator staring at a blank inner-tab pane on reopen.
    return v === 'claude-md' ? 'agents' : (v || null)
  } catch { return null }
}


interface Props {
  project: Project
  onProjectsReload: () => void
  onSplitCreate?: () => void   // show ⊞ button (left free-chat only)
  onSplitClose?: () => void    // show ✕ Close button (right pane only)
  /** Passed to ChatTab for restoring running-state when switching back to the tab. */
  isActive?: boolean
  /** H3: All open project IDs in tab order (for swipe navigation) */
  openProjectIds?: string[]
  /** H3: Called when swipe switches to a different project */
  onSwipeToProject?: (id: string) => void
  /** Sidebar "⚙ Settings" request: when {id} matches this project, switch to the Settings tab.
   *  nonce changes on every request so repeats re-fire even for the already-open project. */
  settingsRequest?: { id: string; nonce: number } | null
  /** spec-079: "open this search hit here" — switch tab, and focus a card when given. */
  navRequest?: SearchNavTarget | null
  /** A go link landed here (lib/goLink.ts): show the chat and re-read which one is active. */
  chatRequest?: { id: string; nonce: number } | null
  /** Live model registry from /api/models; undefined → ChatTab uses the static fallback. */
  models?: { value: string; label: string }[]
  /** Rendered inside a pop-out window (lib/popout.ts): own layout keys, no ⧉ button. */
  popout?: boolean
  /** Inner tab to open on mount (pop-out windows land on the browser). */
  initialTab?: TabId
}

type GitSyncState = 'idle' | 'busy' | 'ok' | 'err'

// ── Agent running indicator (must be inside ProjectActivityProvider) ──────────
function AgentRunningChip({ projectId }: { projectId: string }) {
  const [running, setRunning] = useState(false)

  // Seed state from backend on mount so a mid-run page refresh shows the chip
  useEffect(() => {
    api.projectRunning(projectId)
      .then(res => { if (res.running) setRunning(true) })
      .catch(() => { /* non-critical */ })
  }, [projectId])

  useProjectActivity(evt => {
    if (evt.kind === 'run_start') setRunning(true)
    else if (evt.kind === 'run_end') setRunning(false)
  })

  if (!running) return null
  return (
    <span
      className="agent-running-chip"
      title={t['header.agent_running']}
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 4,
        fontSize: 11,
        color: 'var(--accent)',
        fontWeight: 600,
        animation: 'agent-pulse 1.4s ease-in-out infinite',
      }}
    >
      {t['header.agent_running']}
    </span>
  )
}

// ── Incidents chip (inside provider, uses project.incidents from prop) ────────
function IncidentsChip({ count, onNavigate }: { count: number; onNavigate: () => void }) {
  if (count <= 0) return null
  return (
    <button
      className="incidents-chip"
      onClick={onNavigate}
      title={`${t['header.incidents_chip']} ${count} active incident(s) — go to board`}
      style={{
        background: 'var(--red)',
        color: '#fff',
        border: 'none',
        borderRadius: 4,
        padding: '2px 7px',
        fontSize: 11,
        fontWeight: 700,
        cursor: 'pointer',
        lineHeight: 1.4,
      }}
    >
      {t['header.incidents_chip']} {count}
    </button>
  )
}

// ── Always-mounted: refresh health on run_end (single subscription, no tab dependency) ──
function HealthRunEndRefresher({ refresh }: { refresh: () => void }) {
  useOnRunEnd(refresh)
  return null
}

// ── Header test runner button ─────────────────────────────────────────────────
// Runs test_cmd on demand. Shows a summary (passed/failed + exit code);
// click on summary → modal with full output (which tests failed). No inline output
// in the button — otherwise failure details are invisible.
// `onRun` fires when a run starts: the header uses it to re-run the project health check beside the
// tests. It is a separate result with its own pill, so the tests verdict below stays pure test signal.
function HeaderTestRunner({ projectId, onRun }: { projectId: string; onRun?: () => void }) {
  const [running, setRunning] = useState(false)
  const [result, setResult] = useState<TestResult | null>(null)
  const [showOutput, setShowOutput] = useState(false)

  async function run() {
    if (running) return
    onRun?.()
    setRunning(true); setResult(null); setShowOutput(false)
    try {
      const res = await api.runTests(projectId)
      setResult(res)
    } catch (e: unknown) {
      setResult({
        detected: false, ok: false, cmd: null, exit_code: null,
        output: 'Request failed: ' + (e instanceof Error ? e.message : String(e)),
      })
    } finally {
      setRunning(false)
    }
  }

  // Short summary of results
  let summary: { label: string; color: string } | null = null
  if (result) {
    if (!result.detected) {
      summary = { label: '? no tests found', color: 'var(--text-dim)' }
    } else if (result.timed_out) {
      summary = { label: '⏱ timeout', color: 'var(--red)' }
    } else if (result.ok) {
      summary = { label: `✓ passed (exit ${result.exit_code})`, color: 'var(--green)' }
    } else {
      summary = { label: `✗ failed (exit ${result.exit_code})`, color: 'var(--red)' }
    }
  }

  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
      <button
        className="git-sync-btn"
        style={{ fontSize: 11, padding: '2px 8px' }}
        onClick={run}
        disabled={running}
        title={t['header.run_tests']}
      >
        {running ? t['header.running_tests'] : t['header.run_tests']}
      </button>
      {summary && (
        <button
          onClick={() => setShowOutput(true)}
          title="Show full output"
          style={{
            fontSize: 11, color: summary.color, fontWeight: 700, fontFamily: 'inherit',
            background: 'none', border: 'none', cursor: 'pointer', padding: 0,
            textDecoration: 'underline dotted',
          }}
        >
          {summary.label}
        </button>
      )}
      {showOutput && result && (
        <Modal onClose={() => setShowOutput(false)} className="test-output-modal">
          <h3 style={{ marginTop: 0 }}>Test results</h3>
          <div style={{ fontSize: 12, color: 'var(--text-dim)', marginBottom: 8 }}>
            {result.cmd ? <code>{result.cmd}</code> : 'no tests detected'}
            {result.exit_code != null && ` · exit ${result.exit_code}`}
            {result.timed_out && ' · timeout'}
          </div>
          <pre style={{
            maxHeight: '60vh', overflow: 'auto', fontSize: 12, lineHeight: 1.45,
            whiteSpace: 'pre-wrap', wordBreak: 'break-word',
            background: 'var(--bg-code, rgba(0,0,0,0.25))', padding: 10, borderRadius: 6,
          }}>
            {result.output || '(empty output)'}
          </pre>
        </Modal>
      )}
    </span>
  )
}

export function ProjectView({ project, onProjectsReload, onSplitCreate, onSplitClose, isActive, openProjectIds, onSwipeToProject, settingsRequest, navRequest, chatRequest, models, popout, initialTab }: Props) {
  const [activeTab, setActiveTab] = useState<TabId>(initialTab ?? 'board')
  // A pop-out keeps its divider/collapse/inner-tab state under its own keys, so resizing it
  // never moves the main window's layout.
  const lsKey = (key: string) => (popout ? popoutKey(key) : key)

  // Android back inside a project: return to the tab you came from before Back is allowed to
  // reach the app boundary. One level only, and a back-driven switch is not itself recorded —
  // otherwise Back would ping-pong between two tabs forever and never let go of the app.
  const [tabBack, setTabBack] = useState<TabId | null>(null)
  const lastTabRef = useRef<TabId>(activeTab)
  const backSwitchRef = useRef(false)
  useEffect(() => {
    if (lastTabRef.current === activeTab) return
    if (backSwitchRef.current) { backSwitchRef.current = false; setTabBack(null) }
    else setTabBack(lastTabRef.current)
    lastTabRef.current = activeTab
  }, [activeTab])
  // Hidden project tabs stay out of it: every open project mounts a ProjectView, and a
  // background one claiming Back would dismiss something the operator cannot even see.
  useBackDismiss(!!isActive && tabBack !== null, () => {
    if (!tabBack) return
    backSwitchRef.current = true
    setActiveTab(tabBack)
  })
  // Mobile inner tab: null = show chat (default), TabId = show that inner tab.
  // Restored from localStorage per project so reopening lands where you left off.
  const [mobileInnerTab, setMobileInnerTab] = useState<TabId | null>(() => popout ? (initialTab ?? null) : readMobileTab(project.id) as TabId | null)
  // spec-052 Phase 4a: a card the user chose to "Discuss" on the board → handed to the chat.
  const [discussCard, setDiscussCard] = useState<{ cardId: string; title: string } | null>(null)
  const git = project.health.git
  // Spec-065: module gate — github badge rendered only when the github module is enabled;
  // browser tab added to the tab list when the browser module is enabled.
  const { isEnabled: isModEnabled, loading: modulesLoading } = useModules()
  const browserEnabled = isModEnabled('browser')
  // A pop-out asked to land on the browser of a cockpit whose browser module is off would
  // show an empty pane — fall back to the board once the module list is known.
  useEffect(() => {
    if (!popout || modulesLoading || browserEnabled) return
    if (activeTab === 'browser') setActiveTab('board')
    if (mobileInnerTab === 'browser') setMobileInnerTab(null)
  }, [popout, modulesLoading, browserEnabled, activeTab, mobileInnerTab])
  // Build the visible tab list: base tabs + browser tab when the module is on
  const visibleTabs: Tab[] = browserEnabled
    ? [...BASE_TABS, { id: 'browser' as const, label: t['tab.browser'] }]
    : BASE_TABS

  // Sidebar "⚙ Settings" request → switch to the Settings tab when it targets this project.
  // Keyed on nonce so a repeat request for the already-open project re-fires.
  useEffect(() => {
    if (settingsRequest && settingsRequest.id === project.id) {
      setActiveTab('settings')
      setMobileInnerTab('settings')
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settingsRequest?.nonce])

  // spec-079: search hit → open the right tab here. Same nonce-keyed shape as settings,
  // plus a card id handed to BoardTab so the matched card is highlighted and scrolled to.
  const [focusCard, setFocusCard] = useState<{ id: string; nonce: number } | null>(null)
  const [focusFile, setFocusFile] = useState<{ path: string; nonce: number } | null>(null)
  useEffect(() => {
    if (!navRequest || navRequest.id !== project.id) return
    setActiveTab(navRequest.tab)
    setMobileInnerTab(navRequest.tab)
    if (navRequest.cardId) setFocusCard({ id: navRequest.cardId, nonce: navRequest.nonce })
    if (navRequest.filePath) setFocusFile({ path: navRequest.filePath, nonce: navRequest.nonce })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [navRequest?.nonce])

  const chatsNonce = chatRequest?.id === project.id ? chatRequest.nonce : 0
  useEffect(() => {
    if (!chatsNonce) return
    setMobileInnerTab(null)                       // null = the chat itself on a phone
    setCollapsed(false)                           // on a desktop the pane may be folded away
  }, [chatsNonce])

  // ── Rename state (header inline edit — changes label only, id unchanged) ──
  const [renaming, setRenaming] = useState(false)
  const [renameValue, setRenameValue] = useState('')
  const [renameError, setRenameError] = useState('')
  const renameInputRef = useRef<HTMLInputElement>(null)

  function startRename() {
    // Pre-fill with the current display name (label), NOT the slug/id
    setRenameValue(project.name)
    setRenameError('')
    setRenaming(true)
  }

  function cancelRename() {
    setRenaming(false)
    setRenameError('')
  }

  async function commitRename() {
    const name = renameValue.trim()
    if (!name) { setRenameError(t['project.rename_label_error_empty']); return }
    if (name.length > 80) { setRenameError(t['project.rename_label_error_long']); return }
    if (name === project.name) { cancelRename(); return }
    try {
      await api.renameLabel(project.id, name)
      setRenaming(false)
      setRenameError('')
      // ID is unchanged — no onRenameSuccess rewiring needed
      onProjectsReload()
    } catch (e: unknown) {
      const status = (e as { status?: number }).status
      if (status === 409) {
        setRenameError(t['project.rename_label_error_busy'])
      } else {
        setRenameError(e instanceof Error ? e.message : String(e))
      }
    }
  }

  // ── Structure health: single source of truth (no double-fetch) ────────────
  const [structHealth, setStructHealth] = useState<ProjectStructureHealth | null>(null)

  const refreshHealth = useCallback(() => {
    api.projectHealth(project.id)
      .then(h => setStructHealth(h))
      .catch(() => { /* endpoint may not exist yet */ })
  }, [project.id])

  useEffect(() => {
    refreshHealth()
  }, [refreshHealth])

  // Project health check (real ailments; separate from the structure/capabilities health above)
  const projectHealth = useProjectHealthCheck(project.id)

  // ── Git sync (commit + push in one button) ───────────────────────────────
  const [syncState, setSyncState] = useState<GitSyncState>('idle')
  const [syncMsg, setSyncMsg] = useState<string>('')

  const gitDirty = (git?.dirty ?? 0) > 0
  const gitUnpushed = (git?.unpushed ?? 0) > 0
  const gitNeedsSync = gitDirty || gitUnpushed
  // Dot color: gray if git unavailable, yellow if sync needed, green if clean
  const gitDotClass = !git ? 'gray' : gitNeedsSync ? 'yellow' : 'green'
  const gitDotTitle = !git
    ? 'Git not available'
    : gitNeedsSync
      ? `${gitDirty ? `${git!.dirty} changed` : ''}${gitDirty && gitUnpushed ? ', ' : ''}${gitUnpushed ? `${git!.unpushed} unpushed` : ''}`
      : t['git.sync_clean']

  const onGitSync = useCallback(async () => {
    if (syncState === 'busy') return
    setSyncState('busy')
    setSyncMsg('')
    try {
      const res = await api.gitSync(project.id)
      const parts: string[] = []
      if (res.committed) parts.push(`commit: ${res.message}`)
      if (res.pushed) parts.push(t['git.sync_pushed'])
      setSyncMsg(parts.join(' · ') || t['git.sync_nothing'])
      setSyncState('ok')
      onProjectsReload()
      setTimeout(() => setSyncState(s => (s === 'ok' ? 'idle' : s)), 3000)
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : String(e)
      setSyncMsg(msg.slice(0, 200))
      setSyncState('err')
      setTimeout(() => setSyncState(s => (s === 'err' ? 'idle' : s)), 6000)
    }
  }, [project.id, syncState, onProjectsReload])

  // ── Resize / collapse state (persisted in localStorage) ──────────────────
  const [chatWidth, setChatWidth] = useState<number>(() =>
    readLS(lsKey(LS_WIDTH), CHAT_DEFAULT_PCT)
  )
  const [collapsed, setCollapsed] = useState<boolean>(() =>
    readLSBool(lsKey(LS_COLLAPSED), false)
  )
  // Full-screen chat (left project pane hidden). Opposite of `collapsed`; the two
  // never hold at once — entering either clears the other.
  const [chatMax, setChatMax] = useState<boolean>(() =>
    readLSBool(lsKey(LS_CHATMAX), false)
  )
  // Remember width before collapse so we can restore it
  const widthBeforeCollapse = useRef<number>(chatWidth)

  // Detect narrow viewport — disable resize at/below 768px (matches CSS breakpoint)
  const [narrow, setNarrow] = useState(() => window.innerWidth <= 768)
  useEffect(() => {
    function onResize() { setNarrow(window.innerWidth <= 768) }
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  // Persist changes
  useEffect(() => {
    try { localStorage.setItem(lsKey(LS_WIDTH), String(chatWidth)) } catch {}
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chatWidth])
  useEffect(() => {
    try { localStorage.setItem(lsKey(LS_COLLAPSED), String(collapsed)) } catch {}
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [collapsed])
  useEffect(() => {
    try { localStorage.setItem(lsKey(LS_CHATMAX), String(chatMax)) } catch {}
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chatMax])

  // ── Mobile browser view: the Browser tab stacks browser (top) + chat (bottom) ──
  // No separate "Split" toggle — opening the Browser tab IS the split view. The
  // divider ratio is a per-device pref shared across projects.
  const [mobileBrowserPct, setMobileBrowserPct] = useState<number>(() => readLS(lsKey(LS_MSPLIT_PCT), MSPLIT_DEFAULT_PCT))
  // Persist the per-project mobile view so reopening restores the last inner tab.
  useEffect(() => {
    if (popout) return  // the per-project memory belongs to the main window
    try {
      if (mobileInnerTab) localStorage.setItem(mtabKey(project.id), mobileInnerTab)
      else localStorage.removeItem(mtabKey(project.id))
    } catch {}
  }, [mobileInnerTab, project.id, popout])
  useEffect(() => {
    try { localStorage.setItem(lsKey(LS_MSPLIT_PCT), String(mobileBrowserPct)) } catch {}
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mobileBrowserPct])

  // Vertical divider drag (pointer events → works for touch + mouse). Resizes the
  // top (browser) pane as a % of the stacked area; document-level listeners so the
  // drag survives the pointer leaving the thin handle.
  const stackRef = useRef<HTMLDivElement>(null)
  const onVDividerStart = useCallback((e: React.PointerEvent) => {
    e.preventDefault()
    const el = stackRef.current
    if (!el) return
    function onMove(ev: PointerEvent) {
      if (!el) return
      const rect = el.getBoundingClientRect()
      if (rect.height === 0) return
      let pct = ((ev.clientY - rect.top) / rect.height) * 100
      pct = Math.max(MSPLIT_MIN_PCT, Math.min(MSPLIT_MAX_PCT, pct))
      setMobileBrowserPct(pct)
    }
    function onUp() {
      document.removeEventListener('pointermove', onMove)
      document.removeEventListener('pointerup', onUp)
      document.body.style.userSelect = ''
    }
    document.body.style.userSelect = 'none'
    document.addEventListener('pointermove', onMove)
    document.addEventListener('pointerup', onUp)
  }, [])

  // ── Drag logic ────────────────────────────────────────────────────────────
  const containerRef = useRef<HTMLDivElement>(null)
  const dragging = useRef(false)

  const onDividerMouseDown = useCallback((e: React.MouseEvent) => {
    if (narrow) return
    e.preventDefault()
    dragging.current = true
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'

    function onMouseMove(ev: MouseEvent) {
      if (!dragging.current || !containerRef.current) return
      const rect = containerRef.current.getBoundingClientRect()
      const totalW = rect.width
      if (totalW === 0) return
      // chatWidth = pct of the right part (from divider to right edge)
      const chatPx = rect.right - ev.clientX
      let pct = (chatPx / totalW) * 100
      pct = Math.max(CHAT_MIN_PCT, Math.min(CHAT_MAX_PCT, pct))
      setChatWidth(pct)
    }

    function onMouseUp() {
      dragging.current = false
      document.body.style.cursor = ''
      document.body.style.userSelect = ''
      document.removeEventListener('mousemove', onMouseMove)
      document.removeEventListener('mouseup', onMouseUp)
    }

    document.addEventListener('mousemove', onMouseMove)
    document.addEventListener('mouseup', onMouseUp)
  }, [narrow])

  // ── Collapse / expand ─────────────────────────────────────────────────────
  function toggleCollapse() {
    if (collapsed) {
      // Expand: restore previous width
      setChatWidth(widthBeforeCollapse.current)
      setCollapsed(false)
    } else {
      // Collapse: remember current width
      widthBeforeCollapse.current = chatWidth
      setCollapsed(true)
    }
  }

  // ── Full-screen chat / restore ────────────────────────────────────────────
  // Hides the left project pane so the chat fills the whole width (like a free
  // chat). Clears `collapsed` on the way in so the two states never conflict.
  function toggleChatMax() {
    setChatMax(prev => {
      if (!prev) setCollapsed(false)
      return !prev
    })
  }

  // A path in the chat was clicked: bring up this project's Files tab on it. Full-screen chat
  // hides the left pane, so leave that mode first or the click would appear to do nothing.
  const openFileFromChat = useCallback((path: string) => {
    setChatMax(false)
    setActiveTab('files')
    setMobileInnerTab('files')
    setFocusFile({ path, nonce: Date.now() })
  }, [])

  // ── Inline styles for panels ──────────────────────────────────────────────
  // On narrow screens use CSS classes only (no inline flex-basis override)
  const leftStyle: React.CSSProperties = narrow || collapsed
    ? {}
    : chatMax
      ? { flex: '0 0 0', overflow: 'hidden', minWidth: 0, maxWidth: 0 }
      : { flex: `0 0 ${100 - chatWidth}%`, maxWidth: `${100 - chatWidth}%` }

  const chatStyle: React.CSSProperties = narrow
    ? {}
    : collapsed
      ? { flex: '0 0 0', overflow: 'hidden', minWidth: 0 }
      : chatMax
        ? { flex: '1 1 100%', maxWidth: '100%' }
        : { flex: `0 0 ${chatWidth}%`, maxWidth: `${chatWidth}%` }

  // incidents count: project.incidents is defined in types.ts
  const incidentsCount = project.incidents ?? 0

  // ── H3: Swipe gesture to switch between open project chats ──────────────────
  // Hooks MUST be declared before any early return (Rules of Hooks).
  // SWIPE DIRECTION MAPPING (flip the +1/-1 to reverse):
  // Swipe RIGHT (finger moves right) → NEXT project tab (index + 1)
  // Swipe LEFT  (finger moves left)  → PREVIOUS project tab (index - 1)
  const SWIPE_H_THRESHOLD = 60   // minimum horizontal distance to trigger switch
  const SWIPE_V_MAX       = 30   // maximum vertical drift (to not conflict with scroll)

  const swipeStart = useRef<{ x: number; y: number; scroller: HTMLElement | null } | null>(null)
  const [swipeAnim, setSwipeAnim] = useState<'left' | 'right' | null>(null)
  const contentRef = useRef<HTMLDivElement>(null)

  // Row2 (section tabs) auto-collapse while reading: hidden when the chat feed scrolls
  // DOWN, revealed on scroll up / near top.
  const [navCollapsed, setNavCollapsed] = useState(false)
  const lastFeedScroll = useRef(0)
  const scrollAccum = useRef(0)
  const collapsedRef = useRef(false)      // mirrors navCollapsed for the scroll handler
  const collapseLockUntil = useRef(0)     // ignore scroll churn until this timestamp (ms)

  // Nearest ancestor that can ACTUALLY scroll horizontally — real overflow (not 1px
  // sub-pixel rounding) AND overflow-x is auto/scroll. The old check returned true for
  // any element a hair wider than its box (code blocks, tables, even rounding), which
  // silently disabled the swipe depending on WHERE the finger landed — the root cause
  // of "swipe doesn't switch on the first try". Now we only defer to an element that
  // genuinely scrolls, and only while it still has room to scroll (see handleTouchEnd).
  function hScrollableAncestor(el: EventTarget | null): HTMLElement | null {
    let node = el as HTMLElement | null
    while (node && node !== contentRef.current) {
      if (node.scrollWidth - node.clientWidth > 8) {
        const ox = getComputedStyle(node).overflowX
        if (ox === 'auto' || ox === 'scroll') return node
      }
      node = node.parentElement
    }
    return null
  }

  function handleTouchStart(e: React.TouchEvent) {
    if (mobileInnerTab !== null) return  // only on Chat tab
    const touch = e.touches[0]
    swipeStart.current = {
      x: touch.clientX,
      y: touch.clientY,
      scroller: hScrollableAncestor(e.target),
    }
  }

  function handleTouchMove(e: React.TouchEvent) {
    if (!swipeStart.current) return
    if (mobileInnerTab !== null) return
    const touch = e.touches[0]
    const dy = Math.abs(touch.clientY - swipeStart.current.y)
    // Vertical drift dominates → it's a scroll, not a horizontal swipe: cancel.
    if (dy > SWIPE_V_MAX) {
      swipeStart.current = null
    }
  }

  function handleTouchEnd(e: React.TouchEvent) {
    if (!swipeStart.current) return
    if (mobileInnerTab !== null) return
    const touch = e.changedTouches[0]
    const dx = touch.clientX - swipeStart.current.x
    const dy = Math.abs(touch.clientY - swipeStart.current.y)
    const scroller = swipeStart.current.scroller
    swipeStart.current = null

    if (Math.abs(dx) < SWIPE_H_THRESHOLD || dy > SWIPE_V_MAX) return
    // If the swipe began inside a genuinely h-scrollable element that still has room to
    // scroll in the swipe direction, let it consume the gesture instead of switching.
    if (scroller) {
      const atLeftEdge = scroller.scrollLeft <= 0
      const atRightEdge = scroller.scrollLeft + scroller.clientWidth >= scroller.scrollWidth - 1
      if (dx > 0 && !atLeftEdge) return   // swipe right → element still scrolls left
      if (dx < 0 && !atRightEdge) return  // swipe left  → element still scrolls right
    }
    if (!openProjectIds || !onSwipeToProject) return

    const currentIdx = openProjectIds.indexOf(project.id)
    if (currentIdx === -1) return

    // Swipe RIGHT → next (index + 1); Swipe LEFT → previous (index - 1)
    const delta = dx > 0 ? +1 : -1  // swipe right=+1, left=-1
    const nextIdx = currentIdx + delta
    if (nextIdx < 0 || nextIdx >= openProjectIds.length) return  // edge: no wrap

    const dir = dx > 0 ? 'right' : 'left'
    setSwipeAnim(dir)
    setTimeout(() => {
      setSwipeAnim(null)
      onSwipeToProject(openProjectIds[nextIdx])
    }, 180)  // matches CSS transition duration
  }

  // Collapse the top/section chrome while the chat feed scrolls DOWN, reveal on scroll
  // up / near top. `scroll` does not bubble → capture-phase listener keyed on .chat-feed.
  // Two guards kill the jitter: (1) direction is accumulated, only flipping past a 36px
  // deadzone; (2) after a flip we IGNORE scroll for ~320ms — collapsing grows the feed and
  // the browser clamps scrollTop near the bottom, which would otherwise read as a reverse
  // scroll and oscillate the state every frame during the height transition.
  function applyCollapse(next: boolean) {
    if (collapsedRef.current === next) return
    collapsedRef.current = next
    setNavCollapsed(next)
    collapseLockUntil.current = performance.now() + 320
  }
  useEffect(() => {
    if (!narrow) return
    function onScroll(e: Event) {
      const el = e.target as HTMLElement | null
      if (!el || !el.classList?.contains('chat-feed')) return
      const st = el.scrollTop
      // Near-top: always reveal chrome immediately.
      if (st < 48) { lastFeedScroll.current = st; scrollAccum.current = 0; applyCollapse(false); return }
      // Bottom dead-zone: freeze collapse state when near the bottom. This is the only region
      // where pin-to-bottom (scrollIntoView on each token) and viewport-resize height-clamps
      // fight, causing oscillation. Collapsing chrome here is pointless (nothing below to read).
      const BOTTOM_DEADZONE = 120  // ≈ two chrome rows (~100px) + margin
      const distFromBottom = el.scrollHeight - st - el.clientHeight
      if (distFromBottom < BOTTOM_DEADZONE) { lastFeedScroll.current = st; scrollAccum.current = 0; return }
      // Absorb the reflow churn that our own collapse/expand triggers.
      if (performance.now() < collapseLockUntil.current) {
        lastFeedScroll.current = st
        scrollAccum.current = 0
        return
      }
      const dy = st - lastFeedScroll.current
      lastFeedScroll.current = st
      if (dy === 0) return
      // Reset the accumulator whenever the scroll direction reverses.
      if ((dy > 0) !== (scrollAccum.current >= 0)) scrollAccum.current = 0
      scrollAccum.current += dy
      if (scrollAccum.current > 36) { scrollAccum.current = 0; applyCollapse(true) }
      else if (scrollAccum.current < -36) { scrollAccum.current = 0; applyCollapse(false) }
    }
    document.addEventListener('scroll', onScroll, true)
    return () => document.removeEventListener('scroll', onScroll, true)
  }, [narrow])

  // Always reveal the chrome when switching section or project.
  useEffect(() => {
    collapsedRef.current = false
    collapseLockUntil.current = 0
    scrollAccum.current = 0
    setNavCollapsed(false)
  }, [mobileInnerTab, project.id])

  // Free chat — no left tab panel, chat at full width.
  if (project.is_free) {
    return (
      <ProjectActivityProvider projectId={project.id} active={isActive}>
        <div className="main-content project-free-layout">
          {(onSplitCreate || onSplitClose) && (
            <div className="free-chat-toolbar">
              <span className="free-chat-name">{project.name}</span>
              {onSplitCreate && (
                <button className="split-create-btn" onClick={onSplitCreate} title={t['split.open_second_chat']}>
                  ⊞ Split
                </button>
              )}
              {onSplitClose && (
                <button className="split-close-btn" onClick={onSplitClose} title={t['split.close_panel']}>
                  ✕ Close
                </button>
              )}
            </div>
          )}
          <ErrorBoundary label="Chat">
            <ChatTab project={project} onProjectsReload={onProjectsReload} isActive={isActive} models={models} chatsNonce={chatsNonce} />
          </ErrorBoundary>
        </div>
      </ProjectActivityProvider>
    )
  }

  // ── Mobile narrow branch (≤768px, non-free projects only) ──────────────────
  if (narrow && !project.is_free) {
    return (
      <ProjectActivityProvider projectId={project.id} active={isActive}>
      <OpenFileContext.Provider value={openFileFromChat}>
        <div className="main-content mobile-project-layout">
          {/* Inner tab strip — Row 2 (Row 1 = ProjectTabBar with back btn + usage badge) */}
          {/* Auto-collapse the section tabs ONLY on the Chat tab — chat has a scroll-up-to-reveal
              affordance (the .chat-feed scroll handler). Other tabs (Board/CLAUDE.md/Logs/…) scroll
              their own container with no reveal path, so a collapsed nav would strand the user with
              no way back to Chat. Always keep the nav expanded off the Chat tab. */}
          <nav className={`mobile-inner-tabs${navCollapsed && mobileInnerTab === null ? ' collapsed' : ''}`} aria-label={t['tab.sections_aria']}>
            {/* Project health: no header on a phone, so the pill leads the tab strip (nothing while healthy) */}
            <HealthCheckPill health={projectHealth} />
            <button
              className={`mobile-inner-tab-btn ${mobileInnerTab === null ? 'active' : ''}`}
              onClick={() => setMobileInnerTab(null)}
            >
              💬 Chat
            </button>
            {visibleTabs.map(tab => (
              <button
                key={tab.id}
                className={`mobile-inner-tab-btn ${mobileInnerTab === tab.id ? 'active' : ''}`}
                onClick={() => setMobileInnerTab(tab.id)}
              >
                {tab.label}
              </button>
            ))}
          </nav>
          {/* Content area: chat / Browser-tab (browser stacked with chat) / other tab.
              The swipe handler only acts on the Chat tab (it early-returns elsewhere). */}
          <div
            className={`mobile-project-content${swipeAnim ? ` swipe-anim-${swipeAnim}` : ''}`}
            ref={contentRef}
            onTouchStart={handleTouchStart}
            onTouchMove={handleTouchMove}
            onTouchEnd={handleTouchEnd}
          >
            {mobileInnerTab === null ? (
              <ErrorBoundary label="Chat">
                <ChatTab project={project} onProjectsReload={onProjectsReload} isActive={isActive} chromeCollapsed={navCollapsed} onOpenCard={() => setMobileInnerTab('board')} discussCard={discussCard} onDiscussConsumed={() => setDiscussCard(null)} models={models} chatsNonce={chatsNonce} />
              </ErrorBoundary>
            ) : mobileInnerTab === 'browser' && browserEnabled ? (
              /* The Browser tab IS the split view on mobile: browser on top, chat below,
                 with a draggable divider. No separate Split toggle. */
              <div className="mobile-split-stack" ref={stackRef}>
                <div className="mobile-split-browser" style={{ height: `${mobileBrowserPct}%` }}>
                  <ErrorBoundary label="Browser"><BrowserTab projectId={project.id} /></ErrorBoundary>
                </div>
                <div
                  className="mobile-split-divider"
                  role="separator"
                  aria-orientation="horizontal"
                  aria-label={t['split.mobile_resize']}
                  onPointerDown={onVDividerStart}
                >
                  <span className="mobile-split-grip" />
                </div>
                <div className="mobile-split-chat">
                  <ErrorBoundary label="Chat">
                    <ChatTab project={project} onProjectsReload={onProjectsReload} isActive={isActive} chromeCollapsed onOpenCard={() => setMobileInnerTab('board')} discussCard={discussCard} onDiscussConsumed={() => setDiscussCard(null)} models={models} chatsNonce={chatsNonce} />
                  </ErrorBoundary>
                </div>
              </div>
            ) : (
              <div className="tab-content">
                {mobileInnerTab === 'logs'      && <ErrorBoundary label="Logs"><LogsTab projectId={project.id} projectName={project.name} /></ErrorBoundary>}
                {mobileInnerTab === 'board'     && <ErrorBoundary label="Board"><BoardTab projectId={project.id} isActive={isActive} focusCard={focusCard} onDiscuss={(c) => { setDiscussCard(c); setMobileInnerTab(null) }} /></ErrorBoundary>}
                {mobileInnerTab === 'files'     && <ErrorBoundary label="Files"><FilesTab projectId={project.id} openPath={focusFile} /></ErrorBoundary>}
                {mobileInnerTab === 'memory'    && <ErrorBoundary label="Memory"><MemoryTab projectId={project.id} /></ErrorBoundary>}
                {mobileInnerTab === 'timeline'  && <ErrorBoundary label="Activity"><TimelineTab projectId={project.id} /></ErrorBoundary>}
                {mobileInnerTab === 'settings'  && <ErrorBoundary label="Settings"><SettingsTab projectId={project.id} project={project} health={structHealth} refreshHealth={refreshHealth} models={models} onProjectsReload={onProjectsReload} /></ErrorBoundary>}
                {mobileInnerTab === 'specs'     && <ErrorBoundary label="Specs"><SpecsTab projectId={project.id} /></ErrorBoundary>}
                {mobileInnerTab === 'agents'    && <ErrorBoundary label="Agents"><AgentsTab projectId={project.id} /></ErrorBoundary>}
              </div>
            )}
          </div>
          <HealthRunEndRefresher refresh={refreshHealth} />
        </div>
      </OpenFileContext.Provider>
      </ProjectActivityProvider>
    )
  }

  return (
    <ProjectActivityProvider projectId={project.id} active={isActive}>
    <OpenFileContext.Provider value={openFileFromChat}>
    <div className="main-content project-split-layout" ref={containerRef}>
      {/* LEFT: header + tabs + content */}
      <div className="project-left-pane" style={leftStyle}>
        <div className="project-header">
          <div className="project-header-top">
            <div className="project-header-icon">
              {project.name.charAt(0).toUpperCase()}
            </div>
            <div style={{ minWidth: 0, flex: 1 }}>
              {renaming ? (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                    <input
                      ref={renameInputRef}
                      autoFocus
                      className="rename-input"
                      value={renameValue}
                      onChange={e => { setRenameValue(e.target.value); setRenameError('') }}
                      onKeyDown={e => {
                        if (e.key === 'Enter') { e.preventDefault(); commitRename() }
                        if (e.key === 'Escape') cancelRename()
                      }}
                      placeholder={t['project.rename_header_placeholder']}
                      style={{ fontSize: 18, fontWeight: 600, letterSpacing: '-0.4px', flex: 1, minWidth: 0 }}
                    />
                    <button className="rename-confirm-btn" onClick={commitRename} title={t['project.rename_apply']}>✓</button>
                    <button className="rename-cancel-btn" onClick={cancelRename} title={t['project.rename_cancel']}>✕</button>
                  </div>
                  {renameError && <div style={{ fontSize: 11, color: 'var(--red)' }}>{renameError}</div>}
                </div>
              ) : (
                <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                  <div className="project-title">{project.name}</div>
                  <button
                    className="rename-edit-btn"
                    onClick={startRename}
                    title={t['project.rename_title']}
                  >✏️</button>
                </div>
              )}
              <div className="project-meta-row">
                <span className="meta-chip">
                  <code>{project.cwd}</code>
                </span>
                {structHealth?.security_warn && (
                  <button
                    className="health-badge health-badge-red"
                    onClick={() => setActiveTab('settings')}
                    title={structHealth.security_hint ?? ''}
                  >
                    <span className="git-sync-dot red" /> .env exposed
                  </button>
                )}
                {/* Incidents chip — shown when project has active incidents */}
                <IncidentsChip
                  count={incidentsCount}
                  onNavigate={() => setActiveTab('board')}
                />
                {/* Spec-065: git badge gated on the 'github' module (default ON) */}
                {git && isModEnabled('github') && (
                  <span className="git-status">
                    <span className={`git-sync-dot ${gitDotClass}`} title={gitDotTitle} />
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none"
                      stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"
                      style={{ opacity: 0.5 }}>
                      <circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/>
                      <path d="M6 21V9a9 9 0 0 0 9 9"/>
                    </svg>
                    <span className="git-branch">{git.branch}</span>
                    {git.visibility && (
                      <span
                        className={`git-vis git-vis-${git.visibility}`}
                        title={git.visibility === 'private' ? 'Private GitHub repository' : 'Public (open) GitHub repository'}
                      >
                        {git.visibility === 'private' ? '🔒' : '🌐'}
                      </span>
                    )}
                    {git.dirty > 0 && (
                      <span className="git-dirty" title={`${git.dirty} changed file(s)`}>
                        ~{git.dirty}
                      </span>
                    )}
                    {git.unpushed > 0 && (
                      <span className="git-unpushed" title={`${git.unpushed} unpushed`}>
                        ↑{git.unpushed}
                      </span>
                    )}
                    {/* Sync button shown always (not gated on gitNeedsSync) */}
                    <button
                      className={`git-sync-btn ${syncState}`}
                      onClick={onGitSync}
                      disabled={syncState === 'busy'}
                      title={gitDirty ? t['git.commit_and_push'] : t['git.push']}
                    >
                      {syncState === 'busy' ? '…' : '↑ Sync'}
                    </button>
                    {syncState !== 'idle' && syncMsg && (
                      <span className={`git-sync-msg ${syncState}`} title={syncMsg}>
                        {syncState === 'ok' ? '✓ ' : syncState === 'err' ? '✗ ' : ''}{syncMsg}
                      </span>
                    )}
                  </span>
                )}
                {/* Agent running indicator + test runner — inside provider */}
                <AgentRunningChip projectId={project.id} />
                <HeaderTestRunner projectId={project.id} onRun={projectHealth.recheck} />
                {/* Project health: nothing while healthy, ⚠ N when a real ailment was found */}
                <HealthCheckPill health={projectHealth} />
                {/* Always-mounted: single run_end→refreshHealth path */}
                <HealthRunEndRefresher refresh={refreshHealth} />
              </div>
            </div>
            {!popout && (
              <button
                className="popout-open-btn"
                onClick={() => { if (!openProjectWindow(project.id, activeTab)) window.alert(t['popout.blocked']) }}
                title={t['popout.open_window_hint']}
                aria-label={t['popout.open_window']}
              >⧉</button>
            )}
          </div>

          <nav className="tabs" role="tablist" aria-label={t['tab.sections_aria']}>
            {visibleTabs.map(tab => (
              <button
                key={tab.id}
                role="tab"
                aria-selected={activeTab === tab.id}
                className={`tab-btn ${activeTab === tab.id ? 'active' : ''}`}
                disabled={tab.disabled}
                onClick={() => !tab.disabled && setActiveTab(tab.id)}
              >
                {tab.label}
                {tab.disabled && <span className="tab-soon">{t['common.soon']}</span>}
              </button>
            ))}
          </nav>
        </div>

        <div className="tab-content">
          {activeTab === 'logs'      && <ErrorBoundary label="Logs"><LogsTab projectId={project.id} projectName={project.name} /></ErrorBoundary>}
          {activeTab === 'board'     && <ErrorBoundary label="Board"><BoardTab projectId={project.id} isActive={isActive} focusCard={focusCard} onDiscuss={setDiscussCard} /></ErrorBoundary>}
          {activeTab === 'files'     && <ErrorBoundary label="Files"><FilesTab projectId={project.id} openPath={focusFile} /></ErrorBoundary>}
          {activeTab === 'memory'    && <ErrorBoundary label="Memory"><MemoryTab projectId={project.id} /></ErrorBoundary>}
          {activeTab === 'timeline'  && <ErrorBoundary label="Activity"><TimelineTab projectId={project.id} /></ErrorBoundary>}
          {activeTab === 'settings'  && <ErrorBoundary label="Settings"><SettingsTab projectId={project.id} project={project} health={structHealth} refreshHealth={refreshHealth} models={models} onProjectsReload={onProjectsReload} /></ErrorBoundary>}
          {activeTab === 'specs'     && <ErrorBoundary label="Specs"><SpecsTab projectId={project.id} /></ErrorBoundary>}
          {activeTab === 'agents'    && <ErrorBoundary label="Agents"><AgentsTab projectId={project.id} /></ErrorBoundary>}
          {activeTab === 'browser'   && browserEnabled && <ErrorBoundary label="Browser"><BrowserTab projectId={project.id} /></ErrorBoundary>}
        </div>
      </div>

      {/* DIVIDER — draggable handle (hidden on narrow screens, when collapsed the
          divider stays as the expand affordance, but in full-screen chat there is
          no left pane so the divider is gone entirely). */}
      {!narrow && !chatMax && (
        <div
          className={`project-split-divider${collapsed ? ' divider-collapsed' : ''}`}
          onMouseDown={onDividerMouseDown}
          title={collapsed ? t['split.expand_chat'] : t['split.drag_to_resize']}
          onClick={collapsed ? toggleCollapse : undefined}
        />
      )}

      {/* RIGHT: permanent chat panel — collapse button is now inside ChatTab's merged toolbar */}
      <div className="project-chat-pane" style={chatStyle}>
        <ErrorBoundary label="Chat">
          <ChatTab
            project={project}
            onProjectsReload={onProjectsReload}
            isActive={isActive}
            collapsed={collapsed}
            onToggleCollapse={toggleCollapse}
            chatMax={chatMax}
            onToggleChatMax={toggleChatMax}
            onOpenCard={() => setActiveTab('board')}
            discussCard={discussCard}
            onDiscussConsumed={() => setDiscussCard(null)}
            models={models}
            chatsNonce={chatsNonce}
          />
        </ErrorBoundary>
      </div>

      {/* COLLAPSED STUB — narrow vertical button when chat is collapsed */}
      {!narrow && collapsed && (
        <button
          className="chat-collapsed-stub"
          onClick={toggleCollapse}
          title={t['split.expand_chat']}
        >
          💬
        </button>
      )}
    </div>
    </OpenFileContext.Provider>
    </ProjectActivityProvider>
  )
}
