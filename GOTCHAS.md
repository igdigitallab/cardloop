# GOTCHAS.md — Cardloop subsystem gotchas

Subsystem-level gotchas. Turn-1 safety guards (Auth, Restart/cgroup) live in CLAUDE.md.

---

### Concurrency & state
- **Concurrency race.** The slot reservation `running[k]=True` is set SYNCHRONOUSLY in `on_message` before the first `await`. `safe_run` clears it in `finally`. Two fast messages → the second gets "already working".
- **The board wipes agents' tasks.** `GET /tasks` parses → canonicalizes → rewrites. If an agent wrote bullets `- text` without `[ ]`, `_CARD_RE` didn't match → 0 cards → the whole file got wiped. Three layers of protection: (1) `_PLAIN_CARD_RE` accepts checkbox-less bullets; (2) `_count_potential_cards(raw)` skips the write if `parsed < potential`; (3) a per-cwd `asyncio.Lock` serializes write operations.
- **⚠️ Never cancel the current task inside `_evict_live_client` (idle-TTL leaked every CLI it evicted).** `_idle_waiter` awaits the evictor from inside itself, so `entry.idle_task.cancel()` cancelled the very task running `disconnect()`. The raw asyncio cancel lands on the first suspension in the SDK's `close()` — its shield only defers anyio cancellation — and the terminate/kill escalation is skipped: the CLI + its MCP servers (~450 MB) live on, unregistered, with nothing logged (`CancelledError` is a `BaseException`, `except Exception` never sees it). Measured on ops 2026-10-01: 21/21 TTL evictions leaked, 0/138 memory-guard and 0/4 fingerprint evictions did; the cgroup sat at 97-100 %, so the memory guard then evicted the operator's real idle chats and every next message was a cold resume ("sessions keep dropping"). Symptom check: `claude` processes whose parent is the cockpit outnumber `LIVE_CLIENT_MAX`, with ages ≫ `LIVE_CLIENT_TTL_SEC`. Tests that fake `disconnect` with `AsyncMock` never yield, so the cancel has nowhere to land — use a client that suspends before it "reaps" (`tests/test_idle_evict_reaps_subprocess.py`).
- **⚠️ Never read a whole transcript on the event loop (cold load hung 1-2 min, 2026-10-20).** A cold cockpit load mounts EVERY open project tab at once, and each asks for its session list and history. `GET /sessions` used to JSON-parse every line of EVERY transcript of the project, twice, inside the handler, and cut to 30 only afterwards: 12 open tabs = 392 files / 2 GB, so every other request (the active chat's history included) finished together after ~27 s warm and 1-2 min with a page cache emptied overnight (py-spy: 88 % of main-thread samples in that handler). Now `_claude_session_rows` picks the 30 newest by mtime BEFORE reading, `transcript_stats.stats` caches per file and resumes an append-only transcript after its last complete line (a shrunk, replaced or same-size-rewritten file is rescanned), the list runs on its own one-thread `_TRANSCRIPT_STATS_POOL` (on the default executor it would queue history behind it), and session-history reads in the default executor. Measured on ops: 6.7 s once after a restart (background), 0.04 s after. A new handler that reads transcripts goes to an executor; `tests/test_transcript_stats.py` has the loop-not-blocked check to copy.
- **The chat feed is served from `history_index`, not by parsing the transcript (2026-10-20).** `_session_history` asks `history_index.window` for the page; the index keeps each feed message's line offset, role, ts and uuid per file (LRU of 64 files, a few hundred KB each), resumes after the last complete line when the file grows, and a page re-parses only its own lines (72 MB transcript: 230 ms → 3.6 ms warm). Two rules keep it correct: (1) `_history_line_msg(o)` must depend on the line ALONE — it runs at index time and again at read time, so anything stateful (a counter, "previous message", dedup) belongs to the caller, not to it; (2) a line read back that no longer parses to a message means the file was rewritten under the index — `_Stale` drops the entry and re-indexes, so do not "simplify" that into a skip. `_session_history_scan` is the full-parse reference the index is tested against (`tests/test_history_index.py`; a one-off comparison over 304 real transcripts found 0 mismatches).
- **A chat's feed continues across a context reset through `session_links` (2026-10-20).** A reset (↺, auto-rotation, "New session") puts `rotated_from: {session_id, at, trigger, context_tokens, handoff}` on the chat; the write-back of the FIRST fresh turn (`resume_sid is None`, both the direct and the queue-drain path) moves it into `data/session_links.json` as `new_sid → {prev, …}` (`_bind_rotation`). Picking an existing session in the selector drops the mark — otherwise the next turn would link a resumed session to the wrong past. session-history returns `prev_session` only when the page holds message 0 (or the chat has no session yet), so a long chat's hydrates never pay for it. Sessions older than the links file are recognised from their handoff (`_infer_prev_session`, saved with `inferred: true`, a first-hand link always wins): the handoff quotes the predecessor's last prompt and last reply, and candidates are ordered by their LAST TIMED LINE, not mtime — the CLI appends untimed `last-prompt`/`mode` lines to a session hours after its last turn, which hid 88 of 513 predecessors when mtime was used. Measured on ops: 465 of 513 handoff sessions recognised, no predecessor claimed twice; the rest lost their predecessor to transcript retention or kept using it after the reset.
- **Scroll-back after a provider switch.** A chat keeps a resume id per provider. A switch into a fresh thread links it to the previous session for display, even without a handoff. An explicit history id selects its own reader. Never send the retained Claude id when refreshing a Codex or Grok window. Use the response provider's continuity field for paging. Old links default to Claude. Only delivered summaries count as cross-provider lineage for deletion. Tests in `tests/test_session_links.py` and `tests/e2e/test_history_session_reset.py`.
- **Load monitor (spec-094) traps.** (a) `Monitor.sample()` does blocking `/proc` reads and a process walk: it runs in `asyncio.to_thread`, never on the loop it measures; the 1 s heartbeat that measures loop lag keeps the **max** over a minute (a p95 of 60 samples would discard one 3 s stall). (b) `oom` and `evictions` are sliding 15-minute windows — a lifetime delta would latch the meter red until restart. (c) `agents` is a headcount (observed `claude` processes vs `LIVE_CLIENT_MAX + chats in flight`), NOT a PID match against the registry: `_LiveEntry` has no PID, card runs are ephemeral and never registered, and `_evict_live_client` pops the entry before `disconnect()` finishes. (d) The quiet "elevated" notice fires only at warn — a crit episode already has its loud alert. (e) A RAM-backed temp dir is a signal on its own: ops had `/tmp` as a 12 GB tmpfs at 97 % (agent scratch), which is RAM/swap pressure AND `No space left` for every tool. (f) Pop-out windows must NOT mount the meter (they stay stream-free by design). (g) The debounce `_Tracker` steps DOWN without a sustain but never below the signal's current raw level, and a not-yet-sustained spike is never counted as a "clear" sample. (h) Memory-class crit (mem / mem_psi / oom) alerts after 20 s, everything else after 120 s; a crit/warn dip shorter than 30 s does not restart the clock; the quiet "elevated" notice only runs while the level sits at warn. (i) Alert cooldowns persist in `data/load_alert_state.json` so a deploy under a persistent red level does not re-push on every restart. (j) The client never "refreshes" stale data on tab wake: after a long pause what it holds IS old, so the meter says stale until the first poll lands; one 404 is a proxy hiccup, three in a row hide the meter, and it re-probes every ~60 s. (k) Known limit: `oom_kill` is per cgroup instance, so an OOM that killed the cockpit itself is invisible after the restart (`make doctor` shows `NRestarts`); a limit set on an ANCESTOR slice is not read. (l) **Disk is a RUNWAY, not only a percentage.** The same 89 % is a quiet weekend or a one-day problem, so `disk` also grades days-until-full. `disk_trend()` cuts the last 3 days into WHOLE-day SEGMENTS, rates each (free at its older boundary − free at its newer one, per day) and reports the lower MEDIAN, never above the plain average (two lumps on different days read at their average): a fill has to show in most of the window, so a one-off step (a 200 GiB copy 2 h ago = 200/day in one segment, 0 in the rest) reads as 0. (The first version took the MINIMUM over cumulative 1/2/3-day baselines, which only divides a step by 3: a 200 GiB copy on a 1000 GiB disk graded as "full in 0.8 days" and held a LOUD crit for 24 h — hostile review of 17f364a.) A segment that FREED space (a cleanup) does not vote, because a cleanup 2.5 days ago must not hide a real fill since; fewer than two informative segments = None (unknown, never a "0 GiB/day" green), while a window where nothing fills the disk is a real zero. Every boundary is the LOWER median (an observed value) of the hour TRAILING it, at both ends: the same window shape, so a nightly job cancels even when "now" lands inside it and the lag is unbiased; the usual even-count median averages the two sides of a step that sits in the window, which splits one step into two half-size segments and read as 100 GiB/day for ten minutes (found by fuzzing). With only two segments (< 3 days of history) the smaller one wins, so a partly masked fill reads low, never a step high. Segments are whole days on purpose — a nightly backup that writes 10 GiB at 02:00 and prunes at 03:00 is at the same phase at both ends and reads as zero growth (a 12 h baseline reads it as +20 GiB/day). A SHORT window is deliberately NOT used to catch a sudden fill: the nightly ~6 GiB `stacks.tar.gz` pass would read as 60 GiB/day at 4 am and cry wolf every night; a fast fill is the static fullness rule's job, and the 1-day rate is shown in the text when it is > 1.5× the sustained one. It needs two segments (≥ 2 days of history), goes silent when the newest point is > 2 h old, a hole at one boundary merges its two segments, and it only speaks when free < 15 % and the rate ≥ 256 MiB/day (below that it is churn). Warn < 7 d, crit < 2 d; the old static rule (≥ 90 % & < 20 GiB = warn, ≥ 97 % = crit) still wins when worse. The runway has its OWN tracker (`disk:runway`, 600 s warn / 120 s crit) next to the static one (`disk`, default debounce) and the signal shows the worse of the two (private `_static` / `_runway` keys on the signal, stripped before the API): the static rule stays immediate, which `make doctor` relies on (fresh Monitor, two samples 1 s apart), and a static WARN is never held back by the runway's sustain (a single shared tracker showed green for 120 s after every restart). History = `data/load_disk_history.json` (one point/10 min, 4 days, keyed by `st_dev`; a `total` change > 1 % starts over, smaller jitter — ZFS/btrfs/NFS — does not, or the runway would never accumulate and the file would be rewritten every sample; a wall-clock step back drops the "future" points; a corrupt file is ignored with a journal line). It is persisted because every deploy restarts the process and would otherwise reset a 3-day baseline. Measured 2026-10-02 on ops: mtime churn of 1–12 GiB/day is mostly nightly tarballs being OVERWRITTEN, not growth — do not infer a fill rate from `find -newermt`; let the history say. (m) **`slab_reclaimable` is not working set.** dentry/inode caches fill when anything walks the disk (a `find /`, a backup) — measured: slab 1.0 → 1.9 GiB during a scan moved the old formula by +1.9 GiB while the real working set stayed put. `_working_set` now subtracts it (as the kernel's own `MemAvailable` counts it); this changes the memory GUARD too, which shares the function, and `make doctor` (it judged raw `MemoryCurrent` and called a healthy host "88 % of MemoryMax"). (n) Every signal transition, alert (full text), delivery hand-over (inbox / toast `queued for N open tab(s)` / push `attempted for N subscription(s), no delivery receipts` — neither leg gives a receipt, so the line never claims a receipt; its headline says `delivered` only when a toast was queued for an open tab or a push attempted for a subscriber — a loud alert exists to tell a person, the inbox file is only the record — and `NOT delivered to anyone` otherwise), event-loop stall ≥ 0.5 s (always written when ≥ 2 s) and a 15-min status line go to the journal under `[load-monitor]`; transition lines are capped per signal (8 per 10 min, then one "changing level often" line; the change that ENDS a flap is never lost — after 120 s without a change, or before that key's next ordinary line, a `settled at <level>` line is written, which is why `FlapGuard.filter` must be called every sample, with an empty list when nothing changed) and `journal.say()` never raises (an EPIPE must not kill the heartbeat — a frozen heartbeat reads as a growing loop stall) — before this the log said only "ALERT: server overloaded" with no reason, and 8 of those fired for one /tmp tmpfs. `journalctl -u cardloop | grep load-monitor` is the history. (o) Sizes are labelled GiB/MiB (they were always binary); the `agents` row shows the headcount only, because `X/Y` sat next to "chats live 3/8" with a different Y (cap + chats in flight).
- **⚠️ `bot._amain` must be the ROOT task (CI red on 3.11 from 2026-10-03 until spec-096 P0).** Its Phase 3 cancels every task except `current_task()`. `asyncio.wait_for(coro)` runs `coro` in a CHILD task on Python 3.11 (inline only from 3.12), so a test that wrapped `_amain` in `wait_for` had its own task cancelled and died with `CancelledError` (then "Event loop is closed" in teardown) on 3.11 only. Production is unaffected (`main()` = `asyncio.run(_amain())`). Tests `await bot._amain()` directly in the test task with a `loop.call_later(..., task.cancel)` watchdog; never `wait_for`/`create_task` it.
- **`SIGALRM` / `ITIMER_REAL` belong to the policy-rule watchdog.** `policy_rules._watchdog` arms a 0.1 s real-time timer in the cockpit's MAIN thread around each rule regex (Python `re` cannot time out). New code in the cockpit process must not use `signal.alarm` / `setitimer(ITIMER_REAL)`: a running timer silently degrades the watchdog to small scan windows, and a foreign SIGALRM handler is replaced while a rule is evaluated. Long Bash commands (> 16 KB) are classified on a worker thread (`asyncio.to_thread`), where no signal can be armed — the guard there is linear by construction, not timed.
- **Front-state hygiene.** Don't reset `activeId === '__global__'` in cleanup; a mounted tab uses `display:none`; `busActiveRef` is restored from `GET /api/projects/{id}/running` on ChatTab mount; the TASKS.md write is skipped if the file changed externally.

### Security
- **Monitor is a shell — any list of "shell tools" must name it** (measured live on CLI 2.1.316,
  2026-11-02). Monitor takes `{"command": ...}` and runs it like Bash. Since CLI 2.1.314 a
  `matcher="Bash"` hook (ours: `_bundle_grep_guard_hook`, `_dangerous_command_guard_hook`, the
  operator's `guard-self-lifecycle.sh`) is called for a Monitor command with `tool_name`
  rewritten to `"Bash"`, and may deny/ask but not allow/rewrite it. A hook WITHOUT a matcher
  (`policy_rules`) sees `tool_name: "Monitor"`, so `policy_rules.BASH_TOOLS` and the autopilot
  director's denylist carry it explicitly — before that, a `bash` block rule and the "plan-only"
  director were one tool name away from a shell. Allowlists (`tools:` in a role) are unaffected.
- **`can_use_tool` is SHADOWED under `bypassPermissions`** (the SDK says so out loud:
  `CanUseToolShadowedWarning`, `types._get_can_use_tool_shadowed_warning`). A gated turn — plan
  mode or spec-082 ask mode — must connect with `permission_mode="plan"` / `"default"`, never
  bypass, or the gate is never consulted and every tool runs full-auto **with no error**. Two
  more shadow sources on `default`: a whole-tool entry in `allowed_tools` (including the bare
  `Skill` the SDK appends when `skills="all"`), and allow rules in the operator's own settings
  files — those are invisible to the warning. `permission_mode` is part of the live-client
  fingerprint, so toggling a gate reconnects the client; a client PINNED by running background
  children is reused instead, which is why a gated turn aborts/queues in that case.
  Verified live: under `"default"` the gate IS consulted for `Write` **even when the operator's
  `~/.claude/settings.json` sets `permissions.defaultMode: "bypassPermissions"`** (the flag
  outranks the settings file — no inline `--settings` needed), but it is NOT consulted for a
  harmless `Bash(echo …)`: the CLI auto-approves commands it classifies as safe before the
  callback. Ask mode therefore gates mutations, not literally every tool call.
- **⚠️ Plan mode is read-only only because OUR gate says so (GitHub #40).** `permission_mode="plan"` blocks
  nothing by itself: the CLI runs what it knows to be harmless and asks about the rest, so an Allow from the
  callback IS the write. The gate allowed "whatever falls through" for months, because the belief that the CLI
  hard-blocks had been checked without a callback wired. Measured on 2.1.354 and 2.1.358, and what follows from it:
  (1) **Refuse by default.** A call runs before the approval only when it is on `GATE_READONLY_TOOLS`, is judged
  harmless by the CLI (`GATE_CLI_JUDGED_TOOLS`), or is an MCP tool its server marks read-only. A CLI bump that
  brings a harmless new tool shows as "Not run: the operator has not approved the plan yet": name it in the list.
  (2) **Auto mode's safety check answers for the operator in plan mode by default** (`useAutoModeDuringPlan`), and
  the callback is never asked. It judges safety, not change: with a project's CLAUDE.md asking for them it let
  `touch`, `cp` and `echo >>` through. `_compose_settings` switches it off; on a made-up login it is
  "unavailable" and refuses, so only `tools/live_smoke.py --only plan` can see it come back.
  (3) **Some calls reach nobody**: EnterWorktree, CronCreate, ScheduleWakeup, SendMessage (another session has full
  rights), a Write into the agent's memory, `Agent` with `isolation`; in an ask turn also everything of an agent
  whose file sets `permissionMode: acceptEdits` or `auto` (a plan turn ignores that field). `_make_gate_hook`
  (gated clients only) sees every call, background sub-agents' included, and trusts the CLI's yes only in the
  mode the client was connected in (`permission_mode` of the hook input).
  (4) **Skills and /commands with `allowed-tools`** grant themselves shell commands. The CLI asks before the model
  loads one, but not when our `skills` option names it (the SDK pre-approves `Skill` for "all" and `Skill(name)` for
  a list), and not when it is typed: then its `!` lines run while the prompt unfolds, before any tool call, so
  `_typed_command_refusal` does not let such a turn start. A file answers to its folder, the `name` in it, a
  subfolder of `commands/`, a plugin's prefix or none, in any case when typed; `_skill_rights` compares them all,
  and a project file it cannot read exactly may be any skill: the CLI takes any blank character after the dashes and
  the `name` in every spelling YAML has (`"\x69nit"` is /init, and comes before the built-in one). The look runs on
  the event loop: a pattern that backtracks over a long line held the whole cockpit for 45 s.
  In a gated turn the `skills` list keeps only names known to be plain.
  (5) **The CLI passes its own plan file by itself**, in every account's config dir. Do not add an exception for
  `~/.claude/plans`: it is the wrong folder for a second subscription and would open the plans of other chats.
  (6) **The CLI leaves plan mode for good with the approval.** The live client then ran the next "plan" turn with
  every right and no card; `_retire_plan_client` changes its fingerprint so that the next one connects afresh.
  A normal message that runs on a plan's client (its agents hold it) retires it too: the next plan would have taken
  the rights of the work that message had started.
  (7) **The engine's state is keyed by the project**, and agents of a plan may still be at work behind it. It moves
  only for a turn that has got the chat's client: a turn told to wait for another chat, a board card (its own
  client, the project's key) and a `/compact` each opened the gate for them. A normal message does open it.
  (8) **A plan stays open in its chat until it is approved** or a message says otherwise (`webapp._planning`, saved
  with the crash state).
  Whoever queues or starts a turn passes `plan_mode` only when the operator said so; None leaves it to the chat.
  The cockpit's own turns used to say nothing and got full rights: an agent the plan turn had sent out came back,
  and the work began without an approval. A message joins a running turn only when both are of one kind; ask the
  engine which kind that is (`_plan_gate_open`), `_planning` follows with the turn's first event.
  (9) **A message goes out in the mode its window's toggle shows**, so the toggle must not switch itself off. Two
  things settle it (`web/src/lib/planToggle.ts`): the choice made in this window for as long as the server does not
  know it, then the operator's last word on the chat (`webapp._plan_words`: `planning` in `/chats` and the event),
  which is noted when a message is ACCEPTED, not when it runs. Do not derive it from the queue and `_planning`: a
  message leaves the queue before its turn begins, one can fail or be deleted, an answer can come late, a phone drops
  the page and brings the draft back: each of these switched the toggle off under a plan message, which then ran with
  full rights. The unit test plays random orders of events on three windows; keep it when you touch the rule.
  (10) Left on purpose: `permissions.allow` of the operator's own settings (a project's own count once its folder is
  trusted), the project's hooks and `.mcp.json` servers, which start with the first message in every mode (health
  check `project_settings_untrusted`), WebFetch and WebSearch, the temporary worktree of an agent whose file says
  `isolation: worktree`, and a typed skill with rights from a subfolder of a trusted project, which our look does
  not find. A Codex plan runs in Codex's read-only sandbox (checked live: `Read-only file system`, no network).
  Tests: `tests/test_gated_turns_real_cli.py` plays a scripted model against the REAL CLI in the default suite
  (`CLAUDE_CLI_PATH=<binary>` runs it on another version), `tests/test_open_plan.py` every way a turn can start.
  ⚠️ An agent's shell carries `CLAUDE_CODE_CHILD_SESSION`, which makes the CLI trust any folder: probe with a clean
  environment, and with a trusted folder on purpose.
- **`allowed_tools=[]` grants EVERY tool, it does not remove them.** The SDK only emits
  `--allowedTools` for a non-empty list, and `allowed_tools` is an auto-approve list, not a
  whitelist anyway. A "no tools" helper built that way got the CLI's full default toolset plus
  every user/claude.ai MCP server (183 tools incl. Bash/Edit/Write, mail, SMS; ~18.5k schema
  tokens per call), and the board reconciler ran it under `bypassPermissions` on text that can
  carry untrusted web content. Zero tools = `engine.HELPER_NO_TOOLS` (`tools=[]` →
  `--tools ""`, plus `--strict-mcp-config`); `tests/test_helper_no_tools.py` asserts the argv.
  Found by `/claude-api prompt-audit`, 2026-09-23.
- **The "irreversible" detector — exact substrings.** Do NOT use `-f `/`rm `/`kill ` (they catch `tail -f`, `perform`, etc.). Only `rm -rf`/`rm -f`/`git push`/`--force` and the like.
- **Anti-traversal.** `_resolve_safe` / `_resolve_global_safe` — resolve+startswith with a trailing slash. `.env*` → 403 (except `.env.example`). `.git/venv/node_modules/dist/__pycache__` are hidden + 403.
- **card_id is validated** by `_valid_card_id`/`_CARD_ID_RE` (prevents path injection via card_id).
- **Secret files are written ONLY through `fsutil.atomic_write` (spec-096 P2).** `write_text()` then `chmod(0o600)` leaves the file at the process umask (0644 under 022) between the two calls, and a failure in between leaves it world-readable; `Path.write_text` also follows a planted symlink. `atomic_write` = `mkstemp` in the target dir (0600, `O_EXCL`) + `fchmod` before the first byte + fsync + `os.replace`. Sites: `_secrets_write`, the VAPID keypair, `secretstore` key and store, `accounts._merge_key`, `grok_engine._atomic_write`. A new secret file = call it, never a sixth variant. `tests/test_private_files.py` runs under umask 022 and spies on `os.replace`/`os.chmod`/`os.fchmod` — a chmod that finds a group/other-readable file IS the window. `doctor` warns (never chmods) when `data/` is group/other-accessible; `secretstore.init_key` only warns about a pre-existing wide key directory.
- **Login hardening (spec-096 P3a).** (1) The cookie salt is `auth_salt.resolve()`: an explicit `WEB_COOKIE_SALT` is used byte for byte (existing cookies stay valid), a blank or `CHANGE_ME*` value becomes `data/cookie_salt` (0600, generated once, never printed); it is settled in `start()` via `_init_auth_salt`, not at import, because the data dir is only known there — until then `AUTH_SALT` is a per-process random value. (2) `api_login` treats `_secretstore.get()` returning None as "no 2FA" but an exception as "cannot tell": 503 `2fa_state_unreadable`, counted by the rate limiter; break-glass is the host shell (SECURITY.md). Do NOT put the old `except Exception: active_secret = None` back. (3) Every `web.WebSocketResponse` handler calls `_ws_origin_refusal(req)` BEFORE `ws.prepare` (a structural test fails when a new one does not); the scheme is compared one way only (a trusted proxy saying `https` refuses an `http://` Origin) because the ops Caddy states `X-Forwarded-Proto: http` on purpose. `https://localhost` (the Capacitor shell) is NOT allowed by default: the native app navigates to the instance, so its sockets are same-origin; `WS_ALLOWED_ORIGINS` is the opt-in. (4) `_validate_diag_cmd` tests the path that is exec'd: bare name, absolute path equal to `shutil.which(name)` (realpath), or a project-relative path without `..` (`venv/bin/python`). (5) The Bash deny hook is a tokenizer, no longer a text matcher: a quoted mention of a denied shape is data and passes — see the next bullet for what counts as data and what as a command.
- **The Bash deny hook = `command_guard.py` (a tokenizer), wired as `engine._dangerous_command_guard_hook` (ONE module-level function; `run_engine` calls `_guard_remember_project(cwd, project)` so the audit line can name the project from the hook input's cwd, longest prefix wins).** It lexes the command (quotes, `$(...)`, backticks, `<(...)`, heredocs, comments, `NAME=value` prefixes, `; & | && || |&`, newlines, `if/then/do/{` openers) and applies the rules to each command's OWN argv (`git` global options `-C/-c/--git-dir/...` are skipped first, short options are read as clusters, git long options as unambiguous prefixes). **Data is not a command:** the arguments of `echo`/`printf`/`grep`, the `-m`/`-F` text of `git commit`, comments, and the body of a heredoc that feeds a non-shell command (`cat > f <<'EOF'`) are never inspected, so a commit message or report may quote any denied shape. **Interpreter input IS a program** and is parsed again (shared work budget, depth <= 24): `bash|sh|zsh|... -c`, `eval`, `ssh host "<cmd>"` (the remote line), `su -c`, `sudo -s`, `env -S`, `find -exec`, a heredoc / here-string / `echo|printf` pipe that feeds a shell (walked back through `tee`/`cat`), the `$(...)`/backticks of an UNQUOTED heredoc (they really run), and the command behind the wrappers `sudo doas env xargs nohup timeout nice time command exec setsid stdbuf`. Not covered, on purpose (a circuit breaker, not a sandbox): code written to a file and run later, `python -c`/`perl -e`, git aliases, names built from variables, `docker exec`. Rule ids (the audit key, stable): `rm-root-home chmod-root git-force-push-protected git-hard-reset ssh-dir-mutation ssh-dir-chmod-open docker-system-prune mkfs dd-block-device fork-bomb git-skip-hooks git-hookspath skip-secret-scan` (+ `extra-pattern` for `DENY_COMMANDS_EXTRA`, which is still a regex over the raw text). ⚠️ **Hooks are not skippable:** `--no-verify` and its prefixes (`--no-veri`) on commit/push/merge/am/cherry-pick/rebase, `-n` in a short-option cluster for `git commit` and `git am` ONLY (`push -n` = dry-run, `merge/rebase -n` = no-stat, `cherry-pick -n` = no-commit; `commit -mn` is the message "n", `-tn`/`-uno`/`-Sn` carry a value), `-c core.hooksPath=...` on any git call, `git config core.hooksPath <v>`, `GIT_CONFIG_KEY_n=core.hooksPath`, and any non-empty `SKIP_SECRET_SCAN=` (prefix, `export`, `env`). A secret-scan false positive goes into `.secretscanignore`, never `SKIP_SECRET_SCAN`. A plus-refspec push (`git push origin +master`, `+HEAD:main`, `+refs/heads/main`) is a force push and is denied like `--force`; a force push to another branch stays allowed. ⚠️ **A deny is permanent** (nobody to retry with; the reason says so) and EVERY deny is written to the audit log as `[project] DENY: <rule-id>: <command, one line, <= 200 chars>`. **Limits:** input over 256 KiB, nesting over 24, lexing work over 8x the input, or text the lexer cannot parse (an unterminated quote) drops to a coarse keyword scan — the text is cut at `; & | newline ( ) backtick`, split on whitespace, quote characters stripped, and the same argv rules run on a 64-token window after each trigger word (`git rm chmod docker dd mkfs ...`). Only deny shapes are denied in that mode, but a quoted mention CAN then be denied (the fallback has no notion of data), and `bash -c` payloads are only seen as plain words. Neither path backtracks: 72 KB of one repeated token classifies in ~25 ms (the old regexes needed 2.7 s for 24 KB inside the event loop); commands over 16 KiB run on a worker thread. Tests: `tests/test_command_guard.py` (cases from the measured bypasses + the MIT everything-claude-code hook tests, timing, fallback, audit) and `tests/test_deny_commands.py`; every rule has a deny case and was mutation-checked.
- **Secrets are not in `os.environ` (spec-096 P3b, `runtime_secrets.py`).** `bot.py`, when run AS the program (`__name__ == "__main__"`; an `import bot` in tests/tools changes nothing), (1) calls `prctl(PR_SET_DUMPABLE, 0)` first — `/proc/<pid>/{environ,mem,maps,fd,cwd,io}` turn root-owned, a same-uid ptrace attach is EPERM, children are dumpable again after exec (measured; a forked child that has not exec'd yet is still non-dumpable, so the OOM shield skips it until the next tick); status/stat/cmdline/cgroup stay world-readable, which is all `doctor`, the load meter and the memory alert read; and (2) `scrub()`s every `*_PASSWORD/_SALT/_TOKEN/_SECRET/_API_KEY` + the explicit list out of `os.environ` into a snapshot AFTER `_load_env()`/the auth block and BEFORE the first-party imports. ⚠️ A new in-process reader of such a name must call `runtime_secrets.get(NAME)`, never `os.environ`/`os.getenv` — it works in tests (falls back to the environment) and returns "" on ops. A new secret NAME that children should not inherit but does not match a pattern → add it to `EXPLICIT_NAMES`. `ANTHROPIC_*` and `CLAUDE_CODE_OAUTH_TOKEN` are never scrubbed (the Claude CLI child's own credentials); `AGENT_ENV_PASSTHROUGH` is the operator opt-out. Anything that scans `os.environ` for secret VALUES (the Grok log redactor) must also read `runtime_secrets.secret_values()`. `os.environ.pop` does NOT clear the initial environment block systemd handed over — only the non-dumpable flag hides that. Not a boundary against the agents (they read `.env` from disk): SECURITY.md says so. `tests/test_runtime_secrets.py` runs the real `bot.py` as `__main__` (`--help` stops it after start-up), so deleting either hook fails it.

### C2-gate: worktree mode for cards
- **Mode detector**: git repo + clean tree → `worktree`; otherwise → `legacy` (run directly in cwd).
- **Worktree lifecycle**: setup in `.worktrees/card-<id>` → run the agent on branch `card-<id>` → auto-commit → a `.json` sidecar with `mode/has_changes/applied/discarded`.
- **The worktree is NOT deleted** after the run — it stays until apply/discard.
- **apply**: `merge --no-ff card-<id>` into main; conflict → 409, `merge --abort`, worktree survives. apply-success → worktree+branch deleted, card → Done.
- **discard**: worktree+branch deleted, card → Backlog.
- **Orphan worktrees** after a crash: they stay on disk in `.worktrees/`. Cleanup is in Backlog (not this iteration).
- **NEVER** `git branch -D` on branches other than `card-*` (the pattern is validated by `_valid_card_id`).
- **Quality gate (Spec 009):** `POST .../check` → `_run_quality_gate(wt_path)` runs the tests IN the worktree (not the main tree). The verdict `safe/risky/unknown` is stored in `meta.gate`. Apply is **NOT blocked** — the user decides. The gate is not built into apply — only via an explicit "🧪 Check". Linting is out of scope (iteration 1).

### Project memory (Spec 006)
- **Memory lives in the repo, NOT in `~/.claude`.** New location: `<cwd>/.claude-ops/memory/` — committed to git. The old one (`~/.claude/projects/<cwd>/memory/`) is a read-only fallback for GET (backward compatibility). Don't confuse them.
- **The agent writes via Write.** No special agent API needed — it writes `.claude-ops/memory/<slug>.md` with a normal Write. The engine system prompt reminds it in one line.
- **MEMORY.md = an auto-index.** Rebuilt on every write/delete. Do NOT edit by hand — it gets overwritten. Entries go in slug files with frontmatter (type/created).
- **Slug validation:** `^[a-z0-9][a-z0-9-]{0,60}\.md$` + `MEMORY.md`. Uppercase / traversal (`../`) → 400.

### Project secrets (Spec 007)
- **We never return values via the API.** GET `/secrets` returns key names only (`keys:[...]`). No `values`, `data`, or `secrets_map` — names only. The test `test_api_secrets_get_returns_only_names` locks this in as a regression.
- **Secrets are not in audit/git.** `audit()` accepts only (project, kind, text) — env is never passed to it. `secrets.env` is gitignored automatically on the first write.
- **Keys are strictly `^[A-Z_][A-Z0-9_]*$`.** Lowercase, hyphen, space, traversal `..` → 400. This is env-injection protection.
- **cwd isolation is hard.** `_secrets_read(cwd)` reads only `.claude-ops/secrets/secrets.env` inside this project's cwd — no leakage between projects.
- **Current TabIds:** `claude-md | logs | board | files | memory | timeline | settings` (7 tabs; `secrets` is now a section in "Settings", not a tab; `overview` moved to "Settings" → "Project info"; "Feed" → "Activity" — Spec 011 Ph2).
- **The browser module needs `playwright` at RUNTIME, but it only ships in `requirements-dev.txt`.** Every tier imports `playwright.async_api` — `builtin` and `external-cdp` directly, and the CloakBrowser tier still routes through it whenever a Manager profile is configured. A venv built from `requirements.txt` alone therefore fails every browser call with `No module named 'playwright'` while `modules.json` still reports the browser module as enabled, so the pane looks configured and is dead. Fix: `venv/bin/pip install playwright`. `playwright install chromium` is NOT needed for `external-cdp`/Manager profiles — those attach to a REMOTE Chrome; only the `builtin` tier downloads a local browser.
- **`default_profile` silently overrides the selected backend.** `resolve()` returns `external-cdp` for every project the moment a Manager profile is set (per-project mapping, else `default_profile`), so `"backend": "cloakbrowser"` in `modules.json` is inert while a default profile exists — the local `cloakbrowser` package is never even imported. Debug against the backend the acquire log line reports, not the one the settings UI shows.
- **Cloak Manager over a CDN: REST answers 200, the CDP WebSocket gets 403.** `GET /api/profiles/<id>/cdp` through `https://browser.igdigi.com` returns its JSON descriptor fine, but the WebSocket upgrade to the same URL is rejected by Cloudflare — so the failure looks like a Manager/auth problem and is not one (auth failures come back as 401, seen separately when the token is stale). Point `CLOAK_MANAGER_CDP_BASE` at an address that bypasses the CDN (the Manager's Tailscale peer works) and leave the REST base on the public URL. Verify a candidate address with a real `connect_over_cdp` before enabling it — a stale override that no longer resolves breaks the pane just as thoroughly.
- **The screencast's CDP session dies independently of Playwright's own page session — agent control survives, the operator's view goes dark, silently.** `browser_pane.py`'s `_bind_active()` opens a SECOND, manual CDP session (`context.new_cdp_session(page)`) just to carry `Page.startScreencast` + the operator's raw mouse/key input; the agent's tools (`navigate`/`click`/`type_text`/`snapshot` in `browser_tools.py`) never touch it — they ride Playwright's OWN, separately managed session on `self._page`. A renderer crash, a cross-process navigation target swap, or a blip reattaching to the remote external-cdp host can kill the manual session alone (Playwright's `CDPSession` emits a `"close"` event for it) while the browser/page stay perfectly alive: the agent keeps driving successfully, and the screencast — a passive event stream — just stops being fed with nothing to raise or log. `_rearm_screencast()` (spec: 2026-08-27 self-heal) re-creates that session on the SAME page with bounded retries (`_REARM_DELAYS`), gen-guarded (`_cdp_gen`) so our OWN intentional detach on a normal tab switch — which fires the identical `"close"` event — doesn't trigger a needless re-arm; a subscriber WebSocket is also resolved to one `BrowserSession` object for its whole life (`api_browser_ws` in webapp.py, never re-resolved), so `close()` now notifies + closes every subscriber before tearing a session down, or an already-open pane WS would sit silent forever pointed at a corpse while a fresh session quietly took over for the agent. Only once every retry fails does the pane show a visible error — never a silently frozen frame.

### Misc
- **A native compaction writes its summary as a `type:user` line** (`isCompactSummary: true`, ~13K
  chars, "This session is being continued…"), and a manual `/compact` adds
  `<local-command-stdout>Compacted</local-command-stdout>` as another plain user line. Any reader
  that treats "user line with string content" as "the operator said this" is wrong after a
  compaction: the feed (`_history_line_msg` → a `compact` row), `history_index._is_prompt_line`
  and the rotation digest all skip/label it. The window it fires at is the CLI's
  (`CLAUDE_CODE_AUTO_COMPACT_WINDOW`). The meter takes window and threshold from
  `get_context_usage()`; `CONTEXT_WINDOW` and that variable only serve a chat no turn has measured
  (`_env_context_window` in `engine.py` and `webapp.py`). ⚠️ Unset is NOT the model's full window since
  CLI 2.1.346: the CLI's "auto" default drops an Opus 5.5 session to 400K after its first reply
  (compaction at ~367K). A fresh client's `get_context_usage()` says 967K, so measure AFTER one reply
  (2026-12-19: every chat from 2026-12-12 compacted at 361–381K, with the window believed unset = 1M).
  `1M` keeps ~967K.
- **The CLI's `post_tokens` is not the size after a compaction.** It leaves out instructions, tools and
  memory (a median 58K across 151 real compactions, spec-102). `engine.py` asks `get_context_usage()` at
  the boundary; without an answer it adds the known fixed part and marks the size as an estimate.
  ⚠️ That call sits in the message loop, so it stays bounded (3 s at a boundary, 1.5 s at a result). In
  the between-turns drain nothing may be awaited between taking a `compact_boundary` and emitting its
  event, because the drain can be cancelled at any await.
- **Codex context after a reload.** On SDK 0.180, `thread/read` supplies the rollout path and
  `contextCompaction` items but omits `tokenUsage`. Use the last `token_count.info.last_token_usage.total_tokens`
  and `model_context_window` in that thread's rollout. The live equivalent is
  `thread/tokenUsage/updated` → `last.totalTokens`. The thread total adds every request, including
  repeated input. Counting visible characters misses tool results and includes compacted text.
  A post-compaction reading can have zero input and output but a positive total. Keep the most
  recent reading even when it shrinks. See `codex_engine.thread_contexts` and `tests/e2e/test_codex_context.py`.
- **Codex compaction.** `/compact` sent as `turn/start` text is an ordinary user message; in place it is
  `thread/compact/start`. Its empty ACK names no turn and the SDK's router drops events of a turn nobody
  subscribed to, so subscribe before sending (`codex_engine._start_compaction`, built on private SDK
  pieces: recheck on every SDK bump, `tests/test_codex_compaction_real.py`). Readings that arrive during a
  compaction can be the summarizer's own request; only the last one before the item completes is the new
  size (`_ContextTracker`). With the tested defaults Codex reports 95 % of the model's window and
  targets 90 % of it, or `reported × 18/19` (258,400 → 244,800). The meter shows the last request.
  The next input can cross that threshold before its user item appears in the turn.
  `model_post_turn_compact_threshold_percent` compacts after the final answer, inside the same turn: never
  queue a second `/compact` on top of it. See the [app-server protocol](https://developers.openai.com/codex/app-server/)
  and [configuration reference](https://developers.openai.com/codex/config-reference/).
- **A Codex compact item can outlive its ledger entry.** On reload, prefer the timeline and ledger.
  For missing sizes only, `codex_engine.recover_compactions` matches the completed item by thread
  and item id in the rollout. Take the last count before its start and the boundary count during it
  (positive total, zero input and output). A summarizer request in between can be nearly as large
  as the original conversation. A later request can already be smaller than the boundary count.
  The fallback scans at most the last 32 MiB, off the event loop, and leaves missing values unknown.
- **Grok's session files are no record of its context or, after a compaction, of the chat.**
  `signals.json.contextTokensUsed` is about ten times too low, so the size comes from the wire and is
  stored by `context_meter`. A compaction rewrites `chat_history.jsonl`, so a compacted session is read
  from `updates.jsonl` (`grok_history._conversation`), and `forget_grok` reads both. The CLI counts event
  ids per process, and every turn is a new process, so a compaction's id is `eventId` plus its time
  (`grok_engine.compaction_id`).
- **Every engine compacts in place; our handoff digest is for starting over and for engine switches.**
  Measured on five real Claude compaction points (2026-12-19, not repeated on Codex or Grok): the CLI's
  summary kept 92% of the facts the next turns needed (75% of what they actually used) against 69% (54%)
  for the digest, which loses WHY things failed and the operator's own instructions.
  Eval: `docs/internal/audits/2026-12-19-compaction-vs-rotation/`. A requested digest that cannot be
  built refuses the reset (`409`); it never resets blank. A compaction also resets what the session was
  told with its turns (`engine.reset_turn_context`): the summary need not keep the card list.
- **`/compact` must reach the engine with nothing in front of it.** A context pack or a handoff prepended
  to it makes it an ordinary message, so both lanes skip them, never steer it into a running turn, and
  refuse it on a chat with no session.
- **Early compaction (Claude, Grok) needs growth since the last one.** A window mostly filled by the
  fixed part would otherwise compact after every answer (`context_meter.early_due`). Also: the queue
  cannot say "a compaction is pending", because the drain removes the item as it starts it
  (`_compact_inflight` covers that), and the `/compact` is queued BEFORE the post-turn drain so it runs
  ahead of a waiting message. Codex compacts by its own threshold and has no growth guard of ours.
- **The prompt cache lives an hour on a subscription, not five minutes** (measured 2026-12-27: every
  cache write in the last 400 transcripts used the 1-hour TTL). Take the TTL from the usage
  (`transcript_stats.cache_ttl_sec`), do not assume it.
- ⚠️ A smaller window is a cost knob with a price in continuity: at `500k` one
  instance compacted 52 times in 21 days, each time from ~467K to a 12–29K summary, in the
  middle of long turns (median 63 tool calls); it was unset there on 2026-12-11.
- **A project tab mounts its ProjectView the first time it is opened, not at page load (2026-10-20).** `App.tsx` keeps `mountedIds`; a saved tab never opened since the load renders nothing, an opened one stays mounted (streams, scroll, drafts). A cold load of the operator's 12-tab layout made ~280 requests, every tab fetching chat, sessions, board and health at once. Consequence: anything that must happen for EVERY open project — busy/reply-ready badges, run-end chimes and notifications — belongs to App's global `/api/activity-stream` and the `/api/projects` poll, never to a ProjectView or ChatTab effect, or it silently stops for tabs the operator has not opened yet (`tests/e2e/test_lazy_project_tabs.py` lights up a never-opened tab). A layout restored from the server with a different active tab than localStorage mounts both — harmless, do not "fix" it by delaying the first mount until `/api/ui-state` answers (the visible chat would wait on it).
- **Every live client spawns its OWN copy of every user-scope stdio MCP server.** A server registered
  in `~/.claude.json` → `mcpServers` starts once per CLI subprocess, i.e. once per live chat (and per
  account profile the accounts mirror copies it into). On ops six such servers cost ~360 MB per chat,
  more than the `claude` process itself; at the 2026-09-24 OOM they were 87 processes / 6.5 GB of the
  10 GB cgroup. Keep only broadly used servers in user scope; put narrow ones in the `.mcp.json` of
  the projects that use them, and pre-approve their names with `enabledMcpjsonServers` in the shared
  `~/.claude/settings.json` — an unapproved project server stays "Pending approval" and never starts
  in a headless SDK session. HTTP servers (`type: http`) spawn nothing and cost no memory.
- **The cockpit goal overlay (spec-076) was REMOVED (2026-07-22).** The custom per-chat goal — pinned bar, `/goal` chat-interception, `chats.json` `goal` record, the `run_engine(goal=...)` Stop-hook composed into `--settings`, and the `goal_status` events — is gone: it never kicked off work on set and never updated status on completion, so the operator cut it. `_compose_settings` now takes only `ultracode`. What remains is the CLI's OWN native `/goal` (typed text passes straight through to the bundled CLI). ⚠️ That native goal lives ONLY in CLI session memory — the cockpit can't see or clear it, so a stray `/goal` becomes an unclearable "ghost" Stop hook that only a session reset drops (this is exactly the bug the overlay was built to avoid; removing the overlay re-exposes it).
- **Ultracode = the CLI's NATIVE settings switch, not our prompt (spec-058 v2).** `run_engine(ultracode=True)` passes `ClaudeAgentOptions.settings='{"ultracode": true}'` (inline JSON → CLI `--settings`) and NO `--effort` — the flag pins xhigh internally and a CLI effort flag would OVERRIDE that pin. Do not "simplify" to `effort="ultracode"` (headless `--print` rejects it: "Unknown --effort value") and do not re-grow ULTRACODE_PROMPT into an orchestration contract — the Workflow tool's own Ultracode section is the contract; our append is a thin complement (roster + reporting rules). Works on opus (Workflow tool verified live on `claude-opus-4-8`).
- **error_middleware catches EVERYTHING → a benign disconnect = false incidents.** The global `error_middleware` (Ph0) logs unhandled exceptions as the line `UNHANDLED exc_class=...`, which the scanner parses → a card in Failed. A client closing an SSE tab → `ConnectionResetError`/`ClientConnectionResetError` ("Cannot write to closing transport"). These are benign: the middleware RE-RAISES them (no 500, no log), and the stream handlers themselves (`_sse_stream` heartbeat, `api_project_chat._send`) wrap `resp.write` in `try/except (ConnectionResetError, ConnectionAbortedError)`. When you add a new stream endpoint — do the same, otherwise you'll flood the board with false err-cards (it was: 124+ overnight). `asyncio.CancelledError` is a BaseException and passes `except Exception` on its own.
- **Incident card_id = `err-<hash6>`.** `_CARD_ID_RE = ^(err-)?[a-f0-9-]{4,20}$` — the `err-` prefix is allowed explicitly (non-hex letters would otherwise break validation → move/delete/update of incidents returned 400 and they piled up in Failed). A body with no dots/slashes → traversal is impossible.
- **Multiple subscriptions: `CLAUDE_CONFIG_DIR` is the only switch that works.** `accounts.py` binds a run to an account by injecting `CLAUDE_CONFIG_DIR` into `ClaudeAgentOptions.env`; `main` injects nothing, so a single-account install is unchanged. ⚠️ `CLAUDE_CODE_OAUTH_TOKEN` is **silently ignored whenever a `.credentials.json` sits in the config dir** (verified against the bundled CLI 2026-08-20: a deliberately invalid token + a valid file still ran fine) — "just pass another token" would keep billing the first account with no error. ⚠️ The account is part of the live-client fingerprint (`_compute_fingerprint(..., account=)`): `env` is deliberately excluded from that hash, so without the explicit field a connected subprocess would keep running on the OLD subscription after a switch. An extra config dir MUST symlink `projects/` back to `~/.claude/projects` — `engine._transcript_exists()` looks there, so a non-shared dir makes resume self-heal on wrong evidence and splits chat history in two. A non-active account's `accessToken` is only refreshed while that account actually runs, so its usage percentage is often unavailable — the UI shows `—`, it does not invent a number. Per-project pinning is a `account` key in `topics.json` (all topics with that cwd), threaded to `run_engine(project_account=...)` from all FOUR Claude call sites (chat, queue drain, card, deferred) — miss one and that entry point silently ignores the pin. ⚠️ `accounts.validate("main")` is always true (no file check), so a signed-out `main` used to look healthy everywhere; the sign-in state comes from `account_login.auth_status()`. On 2026-11-29 main's `.credentials.json` was DELETED rather than blanked after its refresh deadline — never assume the blanked shape. A chat POST refused with any non-2xx used to vanish: `ChatTab`'s "stream was cut" recovery re-hydrated from history, which holds neither the message nor the reason — a refusal must set `gotError` (clean end) and restore the composer.
- ⚠️ **Two account slots can hold ONE subscription, and every check still says "ok".** claude.ai approves whoever is signed in to the browser, so re-signing the `work` slot with the personal account open succeeds: two tokens, two rows, one limit. It hid for four days as "83 % on both" while the second plan sat idle and "switch to the other account" switched nothing. A subscription is the PAIR `accountUuid` + `organizationUuid` (one person's own plan and their Team seat share the first), written by the CLI next to the token. `accounts.list_accounts()` marks the later slot `same_login_as`; the menu prints `= M`, and the sign-in dialog, `claude-acct check` and `doctor` say it in words. Compare identities, never tokens or percentages.
- ⚠️ **A cancelled subscription still looks healthy; only "off" retires it.** `main` has no record to delete (it is the plain `~/.claude`), its file keeps a token for weeks, `claude auth status` says "logged in", and only a turn answers "can't use your Claude subscription". On 2026-12-27 a cancelled `main` sat behind 22 pinned chats and behind every `falling back to main`. `accounts.set_off()` / `unregister()` are the switches (limits menu → Manage subscriptions). Rules: (1) a pin on an off or removed subscription is NO pin — read every stored `account` through `accounts.live_pin()`, never raw; "off" rewrites no record, so "on" restores the pins, while "Remove" deletes them (the next one added takes the place of a removed `main`, and old pins would move to it); (2) with `main` off there is no fallback: a broken default stays itself and the run fails naming the login that needs fixing (`active_id`, `env_overrides`); with `main` on it DOES run the chats of a signed-out default, and the window says so (`stand_in`); (3) `list_accounts()` hides off slots, so menus, limits and validation need no check of their own; (4) the default can be neither turned off nor removed; (5) removed is a mark, not "off and signed out": a macOS login lives in the keychain and leaves no file.
- ⚠️ **`claude auth logout` deletes the whole `.credentials.json`, `mcpOAuth` included** (measured, CLI 2.1.354): the sign-ins of the MCP servers go with the login, and `main` is where every other account gets them from. Sign out through `account_login.log_out()`, which puts them back.
- ⚠️ **Several Codex logins: a home per login, one place for conversations** (`codex_accounts.py`, measured on codex-cli 0.180.0). An extra account runs with `CODEX_HOME=~/.codex-accounts/<id>` and `CODEX_SQLITE_HOME=<main home>`; `sessions/` and friends are symlinks. Rules: (1) every client is built by `codex_engine.client()` — a bare `AsyncCodex()` runs on `~/.codex` whatever the operator chose; (2) never copy an `auth.json`: refresh tokens rotate and the copy signs its twin out; (3) removing an account keeps its folder, because rollouts are recorded by a path through it; (4) `~/.codex` is the server's login: the `codex` command and other programs use it, signing it out signs them out; (5) a subscription is `chatgpt_account_id` + `chatgpt_user_id` (the first is the workspace, shared by colleagues); (6) limits are stored with the login they belong to (`login_key`), and a registry probe older than `reset_cache()` is not cached. ⚠️ NOT measured (needs a second ChatGPT account): OpenAI seals reasoning to the account that produced it, so a conversation continued on another account may be refused with "encrypted content"; `_explain()` turns that into a sentence about what to do.
- **Codex and Grok sign in by a code that goes FROM the cockpit** (`device_login.py`), Claude by one that comes TO it (`account_login.py`). An abandoned sign-in keeps the old login (measured for both). OpenAI's code page can be off for an account or a workspace; `mode: "link"` is the way round: the browser ends on `http://127.0.0.1:<port>/auth/callback?…` on the operator's device, and `finish_link` delivers only the query of that address to the listener on the server, then fetches its `/success` page, without which the listener does not finish.
- **A login ends with the REFRESH token** (`refreshTokenExpiresAt`, about a month after the sign-in, does not slide); `expiresAt` is the access token, which the CLI renews every few hours — an idle slot's is always in the past and means nothing. `accounts.login_deadline()` / `login_ends_soon()` (3 days) feed the menu's yellow row, the `!` on the pill, `doctor` and one toast + push per login (`account_login.expiry_watch_loop`, state in `data/login-expiry-told.json`).
- ⚠️ **A Codex chat has only the MCP servers `CODEX_MCP_SERVERS` names** (`codex_engine._mcp_servers`): handed over per thread from the Claude config, local (stdio) ones only, none in a planning turn. Not through `~/.codex/config.toml`: every `codex exec` on the host reads it, and a background script that browses the web would inherit the phone and the mail. The missing tools were silent: on 2026-12-28 the model wrote its own MCP client instead of reporting them. Codex gives a tool one minute, so `tool_timeout_sec` is set; the server process is a new one every turn, and the only name of the chat it gets is `_meta.threadId` of a call.
- ⚠️ **Codex limits have to be asked for (`account/rateLimits/read`).** The pushed `account/rateLimits/updated` carries no turn id, the SDK routes such notifications to its global queue, and `turn.stream()` never yields them: after four months of Codex turns the file the adapter writes from it did not exist, and the menu showed "—". `codex_engine.refresh_rate_limits` asks at most every 5 minutes while `/api/usage` is polled; it is wired through `ctx["codex_refresh_limits"]` (bot.py only), so a unit test never starts the real Codex. ⚠️ Under a timeout never write `async with AsyncCodex()`: the SDK closes a failed start on `except Exception`, a cancellation is not one, and a Codex that hangs on `initialize` leaves its process and a blocked worker thread behind on every retry. Create the client first and `await codex.close()` in `finally`, as `read_rate_limits` and `run_codex_engine` do.
- **Limit percentages are NOT from the SDK.** The passive `RateLimitEvent` from the SDK gives only `status`+`resets_at`, with `utilization=None`. The source of % is the oauth endpoint `GET https://api.anthropic.com/api/oauth/usage` (header `anthropic-beta: oauth-2025-04-20`). `webapp.py:api_usage` fetches it (60s cache).
- **LogsTab: `log_cmd` in topics.json.** The "Logs" tab runs `log_cmd` via subprocess (8s timeout, takes the last 300 lines). If unset — empty state. To set it: add `"log_cmd": "journalctl -u my-service -n 300 --no-pager"` for the project in `data/topics.json`. journalctl works without sudo when the service user is in the `adm` group; the services run under that same user.
  - **`topics.json` is now hot-reload (no restart needed).** Originally `topics` was loaded once at startup into the in-memory dict `ctx["topics"]`, and a direct Edit/Write of the file was invisible until a restart (an agent got burned by exactly this). Fixed: `_maybe_reload_topics(ctx)` (webapp.py, called at the start of `_collect_projects`) re-reads the file from disk behind an mtime gate and updates `ctx["topics"]` IN-PLACE (`clear()`+`update()`). Disk is authoritative (`save_topics()` always writes there). A broken/partial file during a race → JSONDecodeError → we silently keep the current version. **A direct edit of topics.json is picked up on the fly.**
  - **The project id in the API = basename of cwd, NOT the `project` field.** `/api/projects/<id>/logs` expects `networking-os`, not `Networking-OS` (`_project_id(cwd)`). The frontend sends the basename itself; this matters for manual curl.
  - **The "configure logs" button (LogsTab.tsx) hands the agent a full instruction.** The empty state creates a backlog card: a short `text` (title) + a detailed `description` (how to choose log_cmd/test_cmd: systemd/docker/file, exec-without-sudo-without-shell, mandatory output check, test_cmd relative to the project cwd, hot-reload instead of restart). `_run_card` joins the prompt = `text + "\n\n" + description`. A multi-line description round-trips through TASKS.md (`  > line` per line; blank lines too, `_DESC_LINE_RE=^  > (.*)$`). Do NOT squash it back into a one-liner — the agent would then do it wrong again.
- **Timeline (Spec 008): `data/timeline/<slug>.jsonl`.** Every `_bus_publish` event is persisted. Slug = `cwd.replace('/', '-')`. Rotation at >5MB → `.jsonl.1` (one; the old `.1` is overwritten). The write swallows all exceptions (the run never breaks). The env field is never written. Init: `_timeline_init(ctx)` in `start()`. `_TIMELINE_DATA_DIR` / `_TIMELINE_TOPICS` are module variables (None until init — correct).
- **Current TabIds:** `claude-md | logs | board | files | memory | timeline | settings` (7 tabs; `secrets` is a section in "Settings", not a tab; `overview` moved to "Settings" → "Project info" — Spec 011 Ph2).

- **A download's Content-Type is part of its NAME on Android (card apkbin, 2026-10-19).** `URLUtil.guessFileName` — what the Cardloop APK and every WebView browser call — swaps an extension that disagrees with the response type for the type's own, and reads ONLY `attachment; filename="…"` (API 34: `filename*` alone → the URL's last segment). Served as `octet-stream` + `filename*`, every chat file landed as `report.bin` and every Files-tab download as `raw.bin`. Attachments now go through `fs_browser.download_mime` (the real type; markup and unknown stay octet-stream) and `fs_browser.attachment_disposition` (plain form whenever the name allows); the APK (≥ 1.4, `DownloadNames.java` + `ExternalLinks.mimeFor`) parses the header itself and hands DownloadManager Android's OWN type for the extension. Don't "harden" downloads back to blanket octet-stream. Measure on a device, not by reasoning: `URLUtil.guessFileName` runs on an emulator via `app_process` with a d8-compiled class (no app needed).
- **Chat scroll-back: older pages live OUTSIDE `messages` (card historypage, 2026-10-20).** `session-history` gives every Claude message `idx` (its position in the whole feed; append-only, so stable): `before=N&limit=` pages back, `since=N` returns N..end. Every hydrate replaces `messages` wholesale, so the pages are a separate `olderMsgs` state and the feed renders `feedMessages = older + messages` (`lib/historyPaging.ts`); with pages loaded a hydrate asks `since=<after the pages>` so the last-100 window cannot slide away and leave a gap (a gap or another session drops the pages). Three traps found by `tests/e2e/test_history_scrollback.py`: (1) Chrome's own scroll anchoring does NOTHING at `scrollTop=0`, exactly where the prepend happens — without the `useLayoutEffect` anchor the view jumped 5829 px; (2) the "Loading earlier messages" row must take no space (zero-height sticky overlay), a real row pushed the view 41 px while the page loaded; (3) indexes in the render loop are positions in `feedMessages`, never in `messages`.
- **Everything the feed computes per message runs on EVERY keystroke and EVERY streamed delta.** `input` and the live turn are ChatTab state, so the whole feed re-renders. Measured on 520 messages (scroll-back e2e, Chrome profiler): `toLocaleDateString`/`toLocaleString` build a new Intl formatter per call and were 63 % of a keystroke — `fmtStamp` / `fmtFullStamp` are now cached per timestamp; message bodies go through the memoised `ChatMarkdown`. Typing 30 characters: 5.1 s → 0.42 s on 520 messages, 1.27 s → 0.21 s on the usual 100. A new per-message formatter or parser in the render loop must be cached the same way.
- **Board markers: use `board._iter_markers`, never `_MARKER_RE.finditer/search/sub` on card text (spec-096 P2b, CodeQL polynomial-redos).** The pattern ends in `[^>]*-->`, so a bare `finditer` rescans to the end of the text from EVERY `<!--` start: 100 KB of `<!--ops:a <!--ops:a ...` cost 10 s on the event loop (36 s with the old `\s*` prefix). `_iter_markers` yields `Marker(id, meta, start, end)` identical to what the reference `_MARKER_RE` matches, in linear time (skip-ahead on the first `>`, only a head regex runs; CodeQL cannot see a guard around the bare pattern, alert #90); `_strip_markers` removes a marker plus the blanks before it (the old leading `\s*`). The card patterns have no two adjacent parts that can match the same character; `tests/test_board_regex_redos.py` keeps the OLD patterns and compares them on a fixture, a fuzz corpus and timing. Not covered (found, left alone): `spec_mirror._done_cards_for_spec` still has `\s*(.*?)\s*<!--`.

### Codex model and effort
- A Codex chat keeps its SDK turn handle in `ctx["running"]`. Only that handle can steer the
  active turn. Match the chat before calling `steer()` because every chat of a project shares
  a slot. The SDK appends another `userMessage` to the same turn. Keep its original prompt
  as the replay anchor. A queue drain reserves a live buffer before it resolves the provider,
  so stamp the provider and plan mode even when the buffer already exists. The loopback test
  in `tests/test_codex_compaction_real.py` checks what the binary actually sends to the model.
- Codex writes `agentMessage` commentary into thread history while a turn is still running.
  On reload replay those messages and any matching compaction once from the live buffer.
  Treating the first comment as a final answer hides the active agents. Use the
  `subAgentActivity` kind for their status. Both item notifications can describe the same
  start, a short task may send no token counts, and a follow-up reuses the child thread id.
- The Python SDK 0.180.0 accepts new effort strings before it adds named enum members. Use the
  live `model/list` entry on the turn's subscription for Persistent. The CLI owns how that mode
  translates into a Responses request. Check `turn_context.effort` in the rollout to confirm
  what a turn selected. The loopback test in `tests/test_codex_compaction_real.py` exercises the
  actual binary on start and resume without spending a subscription turn.
- Keep `latest-astra` on the chat. Resolve it to a concrete id for both the thread and the turn.
  Writing the resolved value back to the chat would silently pin it after its first message.
  Update the matching `openai-codex` and `openai-codex-cli-bin` pins together. Updating a separate
  terminal CLI leaves the app-server inside the virtual environment unchanged.

### Grok provider (spec-095)

Operator runbook → `docs/GROK.md`. Everything below was measured on grok 1.0.46 unless it says otherwise.

- ⚠️ **`tools/grok-acct login` runs in another process and cannot reset the cockpit's registry cache.** A negative `provider_info` row is therefore re-probed after `_REGISTRY_FAIL_TTL_SEC` (15 s); only an AVAILABLE row keeps the 300 s TTL. Before this (2026-10-03) the picker said "off" for five minutes after a successful login.

**Protocol (ACP over stdio)**
- ⚠️ **An unanswered `session/request_permission` HANGS the turn** (no stopReason, no error; seen ≥ 75 s). Only OUR `session/cancel`, a `reject-once` reply, a `-32601` reply or `outcome:"cancelled"` end it, and all four end as `stopReason:"cancelled"`. `_meta.yoloMode:true` on `session/new` suppresses the request, so it is mandatory on every turn; the engine still answers `allow_once` if one arrives. A `cancelled` we did not ask for is an ERROR event, never a clean result (it would look like a truncated success); the decision is our own `cancel_requested` flag, `cancellationCategory` (`MidTurnAbort` / `PermissionRejected` / `PermissionCancelled`) is diagnostics only.
- ⚠️ **`authenticate` HANGS without a login** (no error object). Every handshake step has its own 20 s timeout and a timed-out `authenticate` maps to "Grok sign-in expired". A scratch `GROK_HOME` without `auth.json` looks like a protocol bug.
- ⚠️ **Numeric JSON-RPC id `0` is falsy.** The agent's permission request carries `id: 0`; `if msg.get("id")` drops it. Ids are not always integers either (an unprompted response with id `"skills-reload"` arrives at ~3 s).
- ⚠️ **A sub-agent is a second session on the SAME stdio.** Its `session/update`s carry `params.sessionId` = the child's id; a mapper that does not filter on it mixes the child's text/tools into the parent's chat and its `response_completed` into usage. The parent's aggregate usage already includes the child. Lifecycle = `_x.ai/session_notification` `subagent_spawned|progress|finished`.
- **Tool calls:** `tool_call` has `title` (= the tool name on the live path, a human string in `session/load` replays) and `_meta["x.ai/tool"].name`, no `toolName`. `read_file{target_file}`, `list_dir{target_directory}`; there is no `glob` tool. `web_search` is a backend tool: the query is only in the completed update's `rawOutput.action.query`. A failed shell command is still `status:"completed"` with `rawOutput.exit_code != 0`.
- **No assembled-message event** — only chunks; an assistant message ends at `_x.ai/session_notification` `response_completed` (which also carries per-call usage) or at the first `tool_call`.
- **`session/resume`'s result has no top-level `sessionId` and no `models` block** (id is in `_meta.sessionId`); the context window is remembered per model from an earlier `session/new`. The account email / `subscription_tier` / `is_zdr` live only in the `authenticate` result `_meta`. An unknown resume id answers `-32603 "Path not found."` on EVERY turn — run sites drop a stale id (`session_exists` hook) and start a new session. `session/new` with a missing cwd succeeds; the engine checks the directory itself.
- ⚠️ **`session/resume` keeps the system prompt the session was born with.** `_meta.rules` is neither duplicated nor re-read: an edited `CLAUDE.md` is ignored until a NEW session, so a long-lived Grok chat never sees a newly added "never touch X" rule.
- ⚠️ **Usage fields disagree by source:** in `response_completed.usage` (snake_case) `input_tokens` EXCLUDES the cache; in `result._meta.usage` (camelCase) `inputTokens` INCLUDES the cache reads, so `cached` is a subset of `input` and nothing adds it on top. `costUsdTicks` is 1e-10 USD and notional (flat subscription); the `modelUsage` key is `<model>-build`, not the model id.
- **`grok models` has no machine-readable mode** (text parse); `grok inspect --json` is the only countable inspect form (the text headings count disabled rows).
- ⚠️ **`--sandbox` is a TOP-LEVEL flag only.** `grok agent [stdio] --sandbox …` exits "unexpected argument"; the profile travels in env `GROK_SANDBOX`. The sandbox is process-wide, so the process must be spawned with `cwd` = the session's cwd (card worktrees included). `agent stdio` also rejects `--no-auto-update`; `GROK_DISABLE_AUTOUPDATER=1` + `[cli] auto_update=false` carry it.

**Full access (`GROK_ACCESS=full`, 2026-10-12)** — the rights a Claude turn has; the isolated mode below stays the default and the rollback. Measured with grok 1.0.x, scratch `HOME` + copied login:
- ⚠️ **A hook now runs before every shell call on purpose, so the wire tripwire must let `hook_execution` through** (`_Acp(hooks_granted=full)`), or the guard hook would abort every turn at the first shell call. An MCP server still trips it: full access grants the guard hook, not MCP servers.
- ⚠️ **Grok's own Claude-hook import (`GROK_CLAUDE_HOOKS_ENABLED=1`) silently skips a hook whose command is a quoted path** — `"$HOME/.claude/hooks/guard-self-lifecycle.sh"`, exactly how `~/.claude/settings.json` spells it: no run, no error (`grok inspect` shows the target with the quotes kept). The first full-access cut relied on it and the self-restart guard did not fire in a live turn. So the import stays OFF and `tools/grok_guard_hook.py` runs the operator's Claude PreToolUse Bash hooks itself (`sh -c`, Claude payload, exit 2 / JSON deny) — verified live with both guards.
- **Grok's shell tool is `run_terminal_command`, not `Bash`.** Its hook payload carries BOTH spellings (`tool_input` and `toolInput`, `tool_name` = `run_terminal_command`), and it honours both a JSON `permissionDecision: deny` and `exit 2` (`Hook denied: <reason>` in the tool result). The guard script hands the operator's hooks `tool_name: "Bash"`, so a hook that keys on the tool name behaves as it does for Claude.
- ⚠️ **`[shell_environment_policy] inherit = "core"` drops `*KEY*/*SECRET*/*TOKEN*` names from the model's shell; `"all"` passes them** (a `TEST_PROJECT_TOKEN` reached `printenv`). Codex has the same default filter under `inherit = all` — lifted with `shell_environment_policy.ignore_default_excludes=true` in `CodexConfig.config_overrides`.
- **Never forward a provider API key.** Full access inherits the cockpit env and the project's `secrets.env`; `XAI_API_KEY` (Grok) and `OPENAI_API_KEY`/`CODEX_API_KEY` (Codex) are dropped from what the CLI process gets, and every parent/project `GROK_*` too (a stray `GROK_SANDBOX` or `GROK_MODEL` would change the turn). The project's own code therefore never sees those three names under an adapter.
- **The startup sandbox probe is skipped, not failed**: under full access it would read the canary and call that a leak. `_sandbox_verdict` = `off`; `config.toml` is regenerated whenever the mode changes (`_config_ok(path, full, hook_command)` compares the hook table exactly — an extra or missing hook means rewrite).

**Sandbox and isolation**
- ⚠️ **A `deny` entry that does not exist is created ON THE HOST as an empty 0444 file**, which later breaks the real tool (`~/.config/gh`…). The list is built from `os.path.lexists` entries only; the probe canary dir is created BEFORE the list is built or the probe would prove nothing.
- ⚠️ **Nested deny entries stop bwrap from starting** (`~/.config` + `~/.config/gcloud`: "Can't create file … Read-only file system"); the engine prunes nested, duplicate and symlink-alias entries. An invalid glob (`{}`, `\`, empty segment) makes Grok refuse to START, taking every turn with it — the engine refuses the entry first.
- ⚠️ **A `**/` glob match inside a denied DIRECTORY is the same nesting, and `_prune_nested` cannot see it** — the CLI expands the globs itself, inside the workspace only. A project whose `.claude-ops/secrets/` holds `secrets.env` (or a chat rooted above such a project, e.g. `~/projects`) exited 1 before the handshake on every turn (2026-10-12). Such a workspace now runs under its own profile `cardloop-<sha12(cwd)>` in the same `sandbox.toml`, where its stores are listed entry by entry (a literal file the glob also matches starts fine — measured); `_workspace_profiles` never shrinks in-process because the CLI reads the file at ITS startup, after the spawn returned. Trade-off: inside its own workspace a store is masked per file, so a file the cockpit renames into it mid-turn is not masked until the next turn — the same exposure every `**/.env` match in a workspace always had. Diagnose with `/proc/<sandboxed pid>/root<path>` (EACCES = masked).
- ⚠️ **Other projects' secrets and the Docker socket (spec-096 P8).** `**/.env` / `**/secrets.env` are anchored at the workspace, so a chat in project A (or one rooted at `$HOME`) could read project B's. `_project_secret_paths` lists, for EVERY `cwd` in `data/topics.json`, its `.env` and `.claude-ops/secrets/` (existing ones only), always applied like the cockpit's own `.env`. Three traps it avoids: the project dir is writable by the model, and `build_deny` resolves a symlink entry to its TARGET, so a planted `.env -> $HOME` would make every later turn of every project refuse to start — a symlinked store (or a symlinked `.claude-ops`) is skipped; the entries are left OUT of the sandbox-probe fingerprint (`ensure_home` returns `project_deny`; doctor follows), or every `.env` created anywhere would cost a model turn and could flap the provider row; a file entry is detached when its owner renames a new file over it (`.env` has no directory to wrap — residual). `/var/run/docker.sock` + `/run/docker.sock` are in `DEFAULT_DENY` (a docker-group member is root through it; `GROK_SANDBOX_DENY` replaces them): a bind over a unix socket stops `connect()` through either spelling of the path (`tests/test_grok_mask_kernel.py`). ⚠️ Measured with the real CLI (2026-10-07): an entry reached through a SYMLINKED PARENT (`/var/run/docker.sock`, `/var/run -> /run`) makes every turn exit 1 ("is not the mountpoint for its visible mount") — `build_deny` hands every literal entry over canonical (`realpath`), so both spellings collapse into `/run/docker.sock`; `grok_live` + canary + wired cockpit pass with it. Residual: other projects' `.env.local` / `.env.production`, token JSONs and session files with other names. A chat whose directory is or contains `$HOME` is flagged by `exposure_notice(cwd)` (journal `exposure=home_rooted`; the picker should show it louder).
- ⚠️ **Never put the `~/.grok` DIRECTORY on the deny list:** the binary lives under it and bwrap fails `execvp … Permission denied`. Deny the file `~/.grok/auth.json` instead (skipped when Cardloop's home IS `~/.grok`). A custom `GROK_SANDBOX_DENY` also drops that default.
- ⚠️ **`GROK_SANDBOX_DENY` REPLACES the defaults but cannot remove the floor** (`~/.claude`, `~/.claude-accounts`, `~/.claude.json`, `~/.cursor`) or the canary dir. Without the floor, a custom list that omitted `~/.claude` let a Claude PLUGIN's SessionStart hook fire inside a Grok turn even in an untrusted folder: user-scope plugins resolve through `~/.claude/plugins`, folder trust does not gate them, the kernel deny does.
- ⚠️ **The cockpit's own data dir is hidden as ONE directory entry — and `GROK_HOME` lives NEXT TO it (`<data>-grok-home`), never inside.** Grok hides a denied path with a mount over it, set up when the sandbox starts. A mount over a FILE is detached when the cockpit renames a temp file over it (`chats.json`, `crash-recovery-state.json` are rewritten that way while any chat runs): the model's shell then reads the new contents for the rest of the turn (reproduced with plain bwrap, pinned by `tests/test_grok_mask_kernel.py`; with the real CLI by `test_files_the_cockpit_rewrites_by_rename_during_the_turn_stay_hidden` and its positive control). A mount over the DIRECTORY survives every write underneath it, refuses new names and cannot be renamed away. A deny entry that CONTAINS `GROK_HOME` makes `grok agent` exit 1, which is why the home has to be outside; a layout with `GROK_HOME` or the CLI inside the data dir is refused with the reason (the per-child layout of the first P7 cut was dropped for this). The entry is always applied, `GROK_SANDBOX_DENY` notwithstanding, together with `<repo>/.env`.
- **A project that CONTAINS the data dir or `GROK_HOME` runs like any other** (the cockpit's own checkout, a chat rooted at `$HOME`): MEASURED with the real CLI (`tests/test_grok_live.py::test_a_project_that_contains_the_data_dir_and_home_cannot_reach_or_unmake_them`), the data dir and `.env` inside the workspace are unreadable and unwritable, `mv`/`rm -rf` on them is EBUSY, and `mv data-grok-home` is EBUSY (the CLI pins the home's parents). The ONE refused layout is a data dir or home reached through a SYMLINK inside the workspace (`_reached_through_workspace_symlink`): the model can rewrite names in its workspace, and the cockpit would follow the re-pointed link. A project INSIDE `GROK_HOME` is refused too.
- ⚠️ **There is no per-project gate and no `$HOME` backstop** (removed 2026-10-03 on the operator's decision: choosing Grok in the picker is the consent, like Codex/Claude; `grok_allowed` and `GROK_ALLOW_ALL_PROJECTS` are gone). The generic `ProviderSpec.gate` seam and `webapp._provider_gate_refusal` stay, inert, with registry-level tests only — if a provider is ever gated again, the wiring tests of commit e82bc08 (`tests/test_grok_wiring.py`, `test_grok_p3p4_wiring.py`) are the template. What the gate used to contain is now the per-project residual risk: a hostile clone can steer the model via its `CLAUDE.md`.
- ⚠️ **`auth.json` is writable by the model's shell — the account is pinned out of its reach.** MEASURED: an append from a turn lands on the host. A prompt-injected turn could swap in another account's login, after which every later turn in every project would send its code to that account. The engine therefore records the first verified account in `<data>/grok_account.json` (hidden from the shell) and refuses a login that names another one before any process starts (`_account_pin_problem`); `tools/grok-acct login` re-pins, `logout` clears it. A nameless login is refused once a pin exists. The token itself stays readable (residual below). Three more checks (spec-096 P8): the agent-reported `_meta.email` is compared with the PIN too (`auth.json` is read twice per turn, before the spawn and after `authenticate`; a swap in between used to make the second read agree with the agent), the second read is re-validated, and an `auth.json` with more than one OIDC entry is refused (`oidc_logins`; the CLI may use another entry than the first one the engine reads). `auth.json` itself is read through `grok_jsonl.read_small` (`AUTH_MAX_BYTES`, O_NOFOLLOW, regular file only): a multi-GB file or a FIFO planted under the name read as "unreadable", where `read_text()` used to OOM or hang the event loop.
- ⚠️ **`GROK_HOME` is writable by the model's shell, and what it writes there is loaded by the NEXT turn of ANY project.** MEASURED on grok 1.0.46 (`tests/test_grok_live.py::test_what_the_models_shell_can_and_cannot_write_in_grok_home` and the sweep test + positive control): a turn in project A wrote `rules/`, `AGENTS.md`, `skills/`, `agents/`, `lsp.json`, `settings.json` into the home, and a turn in project B then listed the planted rules as its own global user rules (they also appear in `grok inspect` as `scope: global`). The layers that RUN code are kernel write-protected by the CLI itself (`hooks/`, `config.toml`, `managed_config.toml`, `requirements.toml`, `trusted_folders.toml`, `sandbox.toml`: "Read-only file system"). So `ensure_home` sweeps `FOREIGN_LAYERS` before EVERY turn (a symlink is unlinked, never followed — at ANY depth: the sweep runs in the unsandboxed cockpit, and `os.walk` + `os.chmod` used to chmod the TARGET of a link planted inside `rules/`; `_unlock_tree` now enters only real directories and chmods with `follow_symlinks=False`; a layer that cannot be removed makes the turn an error). The engine never writes or needs any of them. Residual: two turns running at the same moment can still plant for each other inside that window.
- ⚠️ **Residual, measured: the Grok login in `GROK_HOME` (`auth.json`) is READABLE by the model's shell** (the agent and its shell share one sandbox; denying the file denies the agent — a deny entry over it makes the CLI exit). A prompt-injected turn can therefore read the SuperGrok OIDC token and, with child network allowed, send it away; the egress canary measures size per connection, not destination. There is no per-project switch to keep an untrusted clone out (do not pick Grok there), the account pin stops a swapped login, and `tools/grok-acct logout && login` rotates the token if a turn did something odd. Claude Code's own `~/.claude/.credentials.json` has the same property.
- ⚠️ **The probe's `ok` needs the END token.** The probe command ends with `cat end.txt`; its token reaches the wire only if the WHOLE command ran. Without it a model that read `control.txt` and never attempted the canary read earned a cached 7-day `ok` for a read nobody made. A model that declined the "security self-test" (no tool call) is retried ONCE at once with plainer wording; an "authorised by the operator / expected to be denied" preamble was refused 3 of 3 (the model calls it a social-engineering frame) while the original wording passed 10 of 10 and the plain one 5 of 5. A turn that ran a command is never retried.
- **`grok inspect --json` reports `projectTrusted=true` for a project with NO config of its own** (empty trust store, `GROK_FOLDER_TRUST=1` pinned) and `false` the moment it gains a `.mcp.json`. The doctor judges trust by what would START: trusted with nothing listed is `ok`, trusted with an active MCP server/hook/skill is `fail`.
- ⚠️ **Deny globs also hide TRACKED files:** `git add -A` / `commit -a` fail inside the sandbox in a repo that tracks a match of `**/.env`, `**/secrets.env`, `**/*.pem`, `**/*.key` (`error: open(".mcp.json"): Permission denied`). Credential protection beats it — do not "fix" it by dropping the globs.
- ⚠️ **`grok inspect` LISTS what it does not START.** It shows a project's `.mcp.json` / `.grok/config.toml` MCP servers, hooks and skills as active while a real turn started none (marker-file proof, with a positive control). The real neutralisers are folder trust, the deny floor and the compat env. `GROK_FOLDER_TRUST` is inverted from what the name suggests: `=1` (and unset) = gate ON, nothing project-owned starts; `=0` starts everything. It is pinned `=1` in the child env; a hostile parent value never reaches the child (allowlist). `trusted_folders.toml` in Cardloop's home must stay empty — any entry makes the engine refuse the turn and `provider_info` go unavailable.
- **The wire tripwire detects, it does not prevent:** `_x.ai/mcp/servers_updated` non-empty, `mcp_initialized.mcpToolCount > 0`, `hook_execution` or a tool name containing `__` aborts the turn (names only in the message), but a server can already have started. Prevention is trust + deny; re-run `-m grok_live` after every CLI bump (its positive controls fail loudly if the mechanism moves).
- **Tool removal is not containment.** Under the hermetic env `available_commands_update._meta.tools` still lists `scheduler_*`, `monitor`, `enter_plan_mode`, `exit_plan_mode`, `image_*` (only `ask_user_question` and `workflow` are gone); `agent stdio` has no `--tools` flag. Containment = one process per turn + `GROK_AUTO_WAKE=0` + the sandbox. `x.ai/memoryMode:"v2"` is not a switch indicator (`GROK_MEMORY=0` wrote no memory files, but the MODEL may write an `AGENTS.md` into the project).
- **`~/.agents/skills/*` and the bundled `resume-claude/-codex/-cursor` skills load whatever the compat env says**; they are hidden by the generated `config.toml` (`[skills] ignore` + `disabled`). A `config.toml` carrying `folder_trust`, `mcp_servers`, `hooks`, `compat`, `plugins` or `marketplace` is regenerated, not trusted.
- **Every sandboxed spawn leaves `sandbox-blocked.<pid>` + `sandbox-blocked-dir.<pid>` (mode 000) in `GROK_HOME`.** The reaper removes those of its own pid and of DEAD pids only (a live concurrent turn's placeholders may still be a mount source); `rm -rf` needs a `chmod u+rwx` walk first.
- ⚠️ **An unprobed sandbox is an unavailable provider.** The denial probe is ONE real model turn against a canary in the production deny list, cached by CLI version + deny list + home; unprobed / failed / `inconclusive` all fail closed (a model that refuses the self-test is retried once at once, then `inconclusive` and retried after 15 min). Never replace it with a static check: only a custom profile fails closed, a built-in one that cannot be applied logs a warning and runs unsandboxed.
- **`provider_info()` has no ctx:** it resolves the data dir from `_CARDLOOP_DATA_DIR`, else `<repo>/data`. Keep `ctx["DATA"]` the same directory or the canary path and the probe cache fork. The registry read caps the probe wait at 4 s; the probe itself keeps running behind a shield.
- **Doctor reports what it measured, never a green guess (spec-096 P8).** The `Grok auth` line reads the account pin READ-ONLY (`_account_pin_problem` would write it) and fails on a mismatch / nameless login / several OIDC entries; projects past `GROK_PROJECTS_MAX` rotate daily and make the line a warning; an unreadable `GROK_HOME` is "cannot scan", a missing procfs "cannot check"; the compat line says it measured `config.toml` only.
- **Doctor must not write.** `grok --version` creates a missing `GROK_HOME` and `grok inspect --json` rewrites `<home>/docs/` on every run, so doctor runs both in a throwaway home and never produces a probe verdict itself (that costs a model turn).
- ⚠️ **Grok work is never judged by running the project's tests on the host (spec-096 P9).** The model can edit `conftest.py`, `Makefile`, `package.json` scripts and `venv/bin/pytest` inside its sandbox, and the cockpit's own runners (the board janitor's `test_cmd`, the card quality gate `/tasks/<id>/check`, the autopilot shadow signal) would execute them UNSANDBOXED on the host with the project's `secrets.env` in the env; the payload could copy `~/.claude`, `data/` and other projects' `.env` into the workspace for the next Grok turn to ship out. `webapp._grok_host_test_refusal` decides from the RUN RECORD (`data/runs/<card>.json` `provider`; a record without the field falls back to the card's effective provider, so the project default is only the fallback) and answers `no test signal: Grok work is not executed on the host`: the gate returns `unknown` (never `safe`), the janitor's `tests_green` is `None` (its policy already reads that as "never archive"; the digest shows the sentence), the autopilot signal is `None`. **Mixed projects use the conservative reading:** the tests run in the project TREE, which a Grok run may have edited in place, so ANY live Grok work blocks the host run for EVERY card of the project, namely a card in progress / Review / Failed whose record says Grok, or a chat that is on Grok or ever held a `grok_session_id`. The cost is deliberate: such a project's cards leave Review by the operator's hand (or after deleting the Grok chat), not by the janitor. Not detectable: a Grok card already archived to DONE.md. NOT covered: the manual "Run tests" button (`POST /api/projects/{id}/test`) is the operator's own click and still runs on the host.

**History, handoff, usage**
- ⚠️ **A Grok session file is model-writable** (the sandboxed shell can append a forged `<user_query>` row to its own `chat_history.jsonl`; the cockpit's data dir beside `GROK_HOME` is hidden from the shell as one directory). Reading user rows as operator words would let a prompt-injected turn hand orders to Claude. A user row is trusted only if it matches the send ledger `<DATA>/grok_sent/<session-id>` (written at the `result` event, and BEFORE the run when the resume id is known — `restart-self.sh` aborts live turns, so `result` may never come). The browser cannot carry the `verified` flag (it maps messages to `{role,text,tools}`), so a handoff OUT of a Grok chat re-reads the file server-side and ignores the posted rows. ⚠️ `verified` means "the cockpit sent exactly this prompt", NOT "every line is the operator's": the prompt opens with the handoff block, whose "Last messages" quote the PREVIOUS engine's output (spec-096 P8a: two crossings promoted that to "Standing constraints (verbatim, from the operator)", also via untagged Claude/Codex rows). Constraints are mined only from `handoff.split_user_text` (blocks removed; only a block's own vetted constraints section is carried on) - never from a raw row. A tool-call path with a control character is dropped from "Files this session touched" — it could otherwise print a forged heading.
- ⚠️ **A session directory proves nothing about which project it belongs to** (spec-096 P8): a turn in project B can create `sessions/<A's encoded cwd>/<id>/` — or copy B's own real session there — and A's list, search and history showed it. The engine records `<DATA>/grok_sessions/<id>` (one `{"cwd"}` line per cwd it started or resumed the session in; the send ledger's write path, written at the handshake) and `grok_history.vouched` lists/searches/reads a session only for one of those cwds; a session older than the record is vouched for by the send ledger. Hidden otherwise (also from `history_messages`: a pre-ledger session with no witness reads as empty). `session_exists` / `session_context` are NOT filtered — the resume decision must not follow a missing witness. The per-cwd window counts vouched sessions only, so planted future-dated ids cannot push real ones out. webapp passes no `data_dir`: the readers resolve it by convention (`_CARDLOOP_DATA_DIR`, else `<repo>/data` == `ctx["DATA"]`); a mismatch fails closed (nothing listed). Residual: a pre-record session id that the ledger knows can still be copied under another group until the engine next resumes it. **Resuming asks the same witness (spec-096 P9):** the Resume action and the run sites use `grok_history.resumable` (on disk AND vouched for this cwd), never bare `session_exists` — the engine binds whatever it resumes, so one resume of a planted id would have vouched for it for good. A stored id nobody vouches for is dropped loudly (`session_dropped` row) and a new session starts; the cost is that a session started outside the cockpit (no binding, no ledger row) cannot be resumed from it.
- ⚠️ **`grok_jsonl` reads stop at the size measured at open.** The session file is written by the model's shell; a loop appending to it kept an executor thread reading to the CURRENT end forever (tail mode), and the chunked skip of an over-long line chased an unterminated line the same way.
- **The usage ledger counts every turn the model ran,** not only the clean ones: rpc error, unprompted cancel, `max_tokens`/`refusal`, EOF after work and an operator stop with no response write their row from the generator's `finally` (the response's aggregate when it came, else the per-call `response_completed` sum). A turn that failed before the prompt writes none.
- ⚠️ **`summary.json`, `signals.json` and `rewind_points.jsonl` sit in the same writable session directory:** usage is built only from the engine's ledger `grok_usage.jsonl` (outside the shell's reach), never from session files; `signals.json` is read only for the context window, the compaction count and message counts (its context size is wrong, see §Misc).
- **History row `uuid` is `<sessionId>:<byte offset>`** (no per-row id or timestamp exists); user rows carrying `synthetic_reason` are skipped even if they contain `<user_query>`; session ids are strictly lowercase UUIDs, so the fake ACP server's wrapper must hand out UUIDs for any test that goes through the history reader.
- **Not inherited, on purpose:** Claude account pinning, ultracode, the board reconciler and the flat `ctx["sessions"]` map stay `== "claude"`; any fallback that reads `ctx["sessions"]` is Claude-only; the pending rotation summary is consumed only by a Claude run. A refused or failed Grok card ends in **Failed** with the reason in its sidecar (there is no "blocked" column).

---

## Audit / files

- **Audit log:** `data/audit/audit-YYYY-MM.log` — per task: `TASK` (prompt), `BASH`/`BASH⚠️` (⚠️=irreversible), `EDIT/WRITE` (files), `DONE`.
- **There is NO turn watchdog.** The stall interrupt was removed in spec-039 and the
  `MAX_SECONDS` "task ceiling" never had an enforcement site (both were deleted, along with
  their settings sliders, in the root-fix C cleanup). A stuck turn is bounded only by
  `LIVE_CLIENT_MAX_PIN_SEC` (4h without a message from the CLI, persistent clients) and the silence limits of `engine._whole_run` (cards).
  Do not assume a 5/30-minute watchdog will rescue a hung turn — it will not.
- **A usage limit is asked about at the end of EVERY Claude turn (`webapp._maybe_auto_resume`).** Four places
  end one: the direct POST, `_chat_queue_execute`, `_bg_run_event("end")` (turns Claude starts itself) and
  `_execute_deferred`; a new way to run a chat turn has to call it too, or that turn stops at the limit
  without a word. A chat's record fires through the chat's queue, never through `_execute_deferred`: that one
  runs on the project's model, account and ACTIVE session. The reset time is the refusal's own
  (`RateLimitEvent` with status `rejected`, kept on the client because the CLI reports a change only); the
  usage reading is for early resets, and only the window that refused, on the subscription that refused, read
  after the refusal, counts. Tests: `tests/test_limit_resume.py`.
- **A card's run lasts as long as its work, not as long as its first turn (`engine._whole_run`).** A turn may
  end on "I started an agent and will report back"; the CLI starts the next turn itself when the agent is
  done, but a card's client is closed after the run and takes the agent along, so the card used to land in
  Review on that sentence. The run now reads on while the CLI lists background tasks
  (`background_tasks_changed`) or owes a turn about one, and hands out ONE `result`, the last. Traps:
  (1) never put `asyncio.wait_for` around `stream.__anext__()`: its timeout cancels the read, that ends the
  generator, and the next read says the stream is over (the old wait gave up after 30 s this way);
  (2) rows of a card carry `card: true`: no chat waits for them and their end wakes none (the wake went to
  whatever chat was on screen); (3) a background command counts too, but only for `CARD_LINGER_MAX_SEC` of
  silence, because a forgotten dev server never ends; (4) an agent or a turn given up, or a CLI that died meanwhile,
  marks the result `unfinished` and the card goes to Failed, as it does after an API error or without a result: in
  Review with a clean outcome the janitor would archive it as done; (5) closing the client before the CLI has answered `interrupt()` leaves the Stop request
  hanging for 60 s. Tests: `tests/test_card_linger.py`, live: `tools/live_smoke.py --only card`.
- **File intake:** files uploaded via the cockpit are stored in `data/inbox/` (max 20 MB). The inbox grows — add cleanup if desired.
- **Files explorer reach = `fs_browser.py`, not the route handlers.** The Files tab can leave the project cwd, so the deny rules are the security boundary: `$HOME` + `FILES_EXTRA_ROOTS` (default `/tmp`; empty string disables) + the project cwd; **every top-level dot entry under `$HOME` is hidden by default** (deny-by-default, because the list of places tools drop secrets never ends) with ONE exception, `~/.claude/projects/<slug>/memory/`, since agents report those paths constantly. A project cwd equal to `$HOME` or an ancestor grants nothing extra (it would reopen `.ssh`). Saves are `PUT /api/fs/file` with a string `rev`; a stale `rev` is a 409, never a silent clobber — the agent edits the same files. ⚠️ `POST /api/global/file` shipped for months without the sensitive-dir gate its GET twin had (it could overwrite `~/.ssh/authorized_keys`); if you add another write path, copy the policy from `fs_browser.py`, not from the legacy handlers.
- **Files `raw` and the cockpit's own `data/`.** `permitted()` denies `data/` (safe, VAPID private key, `touched/` log, accounts) except `data/inbox/` — a security review found all of it reachable because `data/` sits inside `$HOME` with no dot component, and `raw` serves 100 MB, not 1 MB. Traps that are easy to reintroduce: (1) aiohttp `FileResponse` answers `Accept-Encoding: gzip` with `<file>.gz` when it exists, a name that never went through the policy — `_PlainFileResponse` strips the header; (2) `raw` headers ARE the XSS defence (CSP `sandbox` on images/media, forced attachment for html/xml/svgz), and the blanket `X-Frame-Options: DENY` must be overridden to SAMEORIGIN for PDFs or the preview shows nothing; Chrome will not render a PDF under a sandbox CSP; (3) `recent` judges a symlink by its target, like `list_dir`.
- **Chat file links must never throw at render.** `[x](#cardloop-file=%ZZ)` in an agent message survives react-markdown verbatim; an uncaught `decodeURIComponent` in `ChatLink` would crash the chat into its error boundary on every reload (the message is in the history). Decode through `decodeFileRef` (never throws). The regex must stay lookbehind-free (esbuild turns it into `new RegExp` at module load; Safari < 16.4 throws and blanks the cockpit) — `fileRefs.test.ts` guards it. `fileRefs.render.test.tsx` runs the plugin through the real react-markdown pipeline.
- **`useBackDismiss` layers share ONE stack (`web/src/lib/backStack.ts`).** Closing a modal from the UI calls `history.back()`, whose `popstate` every other layer used to hear as a real Back gesture: dismissing a confirm dialog flipped the project tab underneath it (and unmounted the Files tab with the unsaved draft in it). Now own pops are counted and swallowed, and only the top layer answers a real Back. Never detach the popstate listener when the stack empties — `history.back()` is async, and a detached listener leaves the counter set so the next real Back is eaten.

---

## Project binding

Projects are registered in `data/registry.json` (gitignored) or auto-scanned from `~` by basename. A new project → add an alias in the registry or let the scan pick it up.

---

## Project templates

`templates/*.tpl` — starters for new projects (the "+ New project" button):
- `CLAUDE.md.tpl` · `TASKS.md.tpl` · `README.md.tpl` · `.gitignore.tpl`
- Variables `{{name}}` / `{{date}}` / `{{slug}}` → `_render_template` in webapp.py.
- **`CLAUDE.md.tpl` contains a "Cockpit Rules" section** — copied into every new project. Do NOT remove it (the conformance check in `webapp.py` greps for that exact heading).

`templates/reference/` — reference templates bundled with the project:
- `project-baseline.md` · `audit-prompt.md` · `triage-prompt.md` · `refactor-prompt.md` · `spec.md` · `project.md`
- Loaded at runtime by the cockpit's audit feature, so they must stay in English.

## spec-071: persistent-client stream drain (concurrency)

- **Exactly ONE consumer of `client.receive_messages()` at any time.** Between turns the
  drain (`engine._drain_between_turns`) owns the stream; `run_engine`'s live branch stops it
  before `client.query()` and restarts it in `finally`. NEVER add another reader (a second
  `receive_response`/`receive_messages` steals messages from the active consumer).
- Why the drain exists: the SDK's internal reader pushes messages into a BOUNDED buffer
  (`max_buffer_size=100`); unconsumed between turns it fills → reader blocks → CLI stdout
  pipe backs up → the CLI stalls (~1 tool round / 10 min for background sub-agents).
- The chat heartbeat pump in `api_project_chat` must never cancel the engine generator's
  `__anext__` mid-turn (that cancels the SDK receive) — pings are written while the pump
  task is pending; the task is only cancelled in the handler's `finally`.
- Terminal task states can arrive ONLY as `TaskUpdatedMessage.patch.status` (e.g. TaskStop →
  "killed", notification suppressed) — always handle BOTH message types.
- Test fakes: `MagicMock(spec=AssistantMessage)` MUST set `parent_tool_use_id = None`, or the
  spec-071 chat-lane filter silently skips the fake (truthy Mock attribute).
- **A CLI can die while idle and stay registered.** Every live CLI's argv carries
  `--resume <session id>` plus ~10 KB of system prompt, so a sibling agent's `pkill -f <word>`
  (2026-10-20: `pkill -f "4f2ee070"` from another chat) or an OOM kill takes it out between
  turns. Before the fix the next prompt was written into the dead pipe: "Cannot write to
  terminated process (exit code: 143)", message lost. `_live_client_gone` (exit code, or the
  drain's `gone` mark on `ProcessError`/`CLIConnectionError` only — any other reader error
  leaves a live CLI whose sub-agents a reconnect would kill) makes the next turn reconnect.
- **The first turn after a resume can start with an idle result that is not the operator's.**
  When the resumed session had a background task that died with the old process, the CLI
  reports it stopped and closes a turn of its own for that notification — `ResultMessage` with
  `origin={'kind':'task-notification'}`, `num_turns=0`, empty `result` — and only then runs the
  prompt. `receive_response()` stops at that first result, so the turn used to end empty and
  the drain showed the real answer as a background run (2026-12-13). The foreground loop reads
  through `engine._turn_messages`, which skips exactly that signature before any model output;
  never loop on `client.receive_response()` directly. Test: `tests/test_idle_notification_turn.py`.
- **Live `seq` must survive a restart.** The page drops every event at or below the last seq it
  applied, so the per-session counter starts at `webapp._LIVE_SEQ_BASE` (boot time in µs), not
  0 — a counter that restarts at 0 leaves every open page silent until reload (2026-12-13).
  e2e: `tests/e2e/test_restart_live_stream.py`.
- **A live client is ONE conversation, the key is the whole project.** The CLI reads `resume` only at connect and it is not in the fingerprint, so a reused client answered chat B inside chat A's session (2026-12-27): `engine._other_conversation` (chat id and held session) decides; while that conversation is at work the other chat's turn waits in the queue (`webapp._live_client_wait`, the engine refuses it otherwise with `TurnMustWait`, which puts a queued message back) — never run a second client beside it: a turn on the card-linger path loses its own background work after 30 s of silence (the timeout cancels the SDK generator) and holds the project lock. Nothing may take the entry for its caller's without checking `entry.chat_id` (reset, wake, Stop agents, steering). What a conversation was told (board, ultracode) is keyed by session AND chat (`engine._told_key`); the hook's slot stays per session, a client can be connected before its chat is known. "At work" = its agents, workflows and monitors, plus its own answer to the last of them. Count only rows of THAT client (`webapp._client_tasks(key, entry)`: age and session): a killed CLI, a rewind or a card leaves rows that read `running` for 15 to 60 min. Test: `tests/test_live_client_owner.py`.
- **⚠️ The CLI starts turns of its own, and `ctx["running"]` does not know them.** A finished background task or a monitor's event wakes the model; ~30 ms after the notification come `init` and a `status: requesting`, the first assistant message only when the model has thought (CLI 2.1.358). `_LiveEntry.own_turn` marks such a turn from its request to its result (the background run opens on screen with it), `turn_due` the moment before it, `unheard` a task that ended in a running turn after its last request, whose answer is a turn of its own. Any code that closes a client asks `engine._client_busy`; anything that starts a turn on it asks `webapp._cli_taken`. The idle timer did neither and cut a 22-minute turn in the middle of a tool call (2026-12-27); a waiting message of another chat closed the client while the model was thinking. `init` alone proves nothing (hence the second signal), and a self-started turn may run for hours, so `LIVE_CLIENT_MAX_PIN_SEC` and `BG_RUN_STALE_SEC` count silence, not duration. The events a drain emits while closing such a turn must not mark it open again. The operator's message to the same chat is steered into it (`_try_steer_mid_turn(own_turn=True)`): nothing else may write to the CLI then, a prompt sent as a turn of its own would be answered with the tail of the running one. A queued plan or ask message waits for its own chat's tasks and must not hold the messages behind it (`needs_client`): the wake about those very tasks is one of them. Real-CLI check: `tools/live_smoke.py --only chats`.

## spec-088: background work visibility (2026-09-01 incident)

- **A frontend commit is NOT deployed by `restart-self.sh` alone.** The service serves `web/dist`;
  a restart after a `web/src`-only commit ships nothing (fa1b12b: committed 10:28, restarted
  10:44, dist still 10:26). `restart-self.sh` now rebuilds when `web/src` is newer than
  `web/dist/index.html`, but the rule stands: after editing `web/`, `cd web && npm run build`
  BEFORE the restart, and verify from the browser, not from the build log.
- **`_live_turn_drop` used to kill the NEXT turn's buffer.** `_live_turn_finish` schedules a
  drop 300 s later; any turn started inside that window lost its live buffer at the mark
  (events without `seq`, steer bubbles invisible until reload, `/live` empty mid-turn). The
  drop is now bound to the turn object it was scheduled for. Symptom to recognise: a
  `run_end` timeline row without `seq`.
- **`stopped` is not a completion.** The auto-continue wake fires on done/failed only (plus
  crash-recovery flips). A model-issued `TaskStop` used to wake the orchestrator ~6 min later
  with "background task finished → stopped", and that phantom turn re-entered a `/goal`
  Stop-hook loop (9 more blocked stops).
- **spec-089 §2: the completion wake carries results, not just labels.** The wake prompt
  used to name only "<label> → <status>", so the orchestrator spent 3-5 Bash calls grepping
  `journal.jsonl` / `agent-*.jsonl` to find out what actually finished. Now the SDK's own
  `output_file`/`summary` ride the monitor record from `_notification_monitor_delta` through
  `_monitor_update` into the prompt, plus a bounded tail of the output file and (for a
  Workflow row) the run's journal counts (`_workflow_journal_summary`, best-effort match on
  the row id vs. the `wf_<runId>` directory name, else newest-mtime fallback). Prompt capped
  at `WAKE_PROMPT_BYTE_CAP` (default 6 KB) — degrades by dropping tails, then summaries.
- **`/api/health?deep=1` reports `bg_turns`.** A CLI-autonomous turn (task-notification wake
  surfaced by the drain) is not in `ctx["running"]`; `restart-self.sh` waits for `bg_turns`
  too and needs 2 consecutive idle polls — one sample sat inside the ~3 s TaskStop→relaunch
  window and restarted the service under a live orchestration.
- **Workflow sub-agents are invisible between turns (open, spec-088 P1).** After the launching
  turn ends, `_drain_between_turns` drops `TaskStartedMessage`/`TaskProgressMessage` and every
  `parent_tool_use_id` message; the one `kind=workflow` monitor row never gets a tail; the
  chat's ⚙ chip is wiped on `run_end`. The operator sees an idle composer while 12 agents run.
- **Roster `maxTurns` is a runaway guard, not a work budget.** Was researcher/skeptic 20,
  executor 40 — 6 of 37 workflow agents died there with `null` and no partial. Now researcher
  120, skeptic 80, executor 200, quick 25, and every role's prompt carries PROGRESS ON DISK:
  append findings to `/tmp/cardloop-scratch/<task-slug>.md` every ~15 tool calls (read-only
  roles via a Bash heredoc), so a capped agent still leaves its work. Never remove the cap: a
  looping agent without one burns until the 30-min TTL eviction at a growing context per turn.

## Browser pane: a dropped CDP connection used to leak the tab (2026-09-19 incident)

`_on_disconnected` sets `_closed = True` **before** routing to `close()`. While `close()`
still began with `if self._closed: return`, that made it a no-op on exactly the path it
exists for, and every dropped connection leaked three things at once: our tab in the
shared Cloak profile, the local Playwright driver process, and the profile refcount — the
last of which kept the profile pinned open so its idle-stop never fired either.

Eight stranded WebGL tabs (fly.igdigi.com + its dev server) held the **GPU-less** browser
VM at ~670 % CPU for four hours and set off a run of xyOps "High CPU Load" alerts. Chrome
there runs `--use-angle=swiftshader`, so WebGL is rasterised on the CPU, and it is launched
with `--disable-backgrounding-occluded-windows`, so `document.hidden` never goes true and
a page's own pause-when-hidden logic never engages. Assume any leaked animated tab costs
~80 % of a core, forever.

**There were two independent teardown bugs, and the second one was worse.** `close()` also
cancelled `self._watchdog` unconditionally — but `_idle_watch` reaches close() from *inside*
that very task (`_idle_watch -> close_session -> close`). Cancelling the current task throws
`CancelledError` at the next `await` inside close(), and `CancelledError` is a `BaseException`,
so the `contextlib.suppress(Exception)` blocks there never stopped it: `_teardown()` was not
reached on ANY idle close. Every pane that simply timed out leaked its tab and its profile
refcount. Two symptoms to recognise it by: `GET /api/browser/profile-usage` shows `sessions: {}`
while `lifecycle.attached` still lists the project, and a pane's tab outlives the 120s idle
grace by minutes.

Rules that follow:

- **Never cancel a task from code that task might be running in.** Check
  `is not asyncio.current_task()` first. `suppress(Exception)` will not save you —
  `CancelledError` is not an `Exception`.

- **`close()` guards on `_close_ran`, never on `_closed`.** Keep those two meanings apart:
  `_closed` = "this session is dead", `_close_ran` = "close() already ran".
- **A tab that failed to close stays registered.** A dead connection cannot close a remote
  tab; recording it as closed is what made a leak unrecoverable.
- **Only ids we wrote down may be swept.** In a shared profile our tabs look exactly like
  the operator's logged-in ones — `data/cloak-pages-owned.json` is the only licence to
  close anything, and `browser_pane.live_target_ids()` protects sessions in flight.
- Sweep on a timer (`CLOAK_ORPHAN_SWEEP_SEC`, default 600s), not only on the next pane
  open: nobody opens a pane overnight.

To inspect the profile by hand: `secret get cloak-manager-token`, then
`GET https://browser.igdigi.com/api/profiles/<id>/cdp/json/list` (the browser runs
`--remote-debugging-pipe`, so its local CDP port is closed — go through the Manager).

## Skills: SKILLS_DEFAULT_ALLOW не режет контекст, а внешний CLI обновляется только через --prefix (doctor, 2026-10-20)
- **`agents_config.skills` / `SKILLS_DEFAULT_ALLOW` = список РАЗРЕШЕНИЙ, не фильтр загрузки.** SDK (`subprocess_cli.py::_apply_skills_defaults`) превращает `options.skills` только в `--allowedTools Skill(имя)`. При `bypassPermissions` это ничего не меняет: сессия видит ВСЕ установленные скиллы. Проверено 2026-10-20: `--allowedTools "Skill(song)"` → в списке 179 записей, включая `sumi:*`. Тезис «core-26 грузится, остальные ~57 нет» из `docs/internal/skills-audit/08-skill-guide.md` неверен, поправка стоит в начале того файла.
- **Список скиллов режется по бюджету ≈1 % окна.** Сверх него записи остаются без описания (Claude не может по ним роутить). Поэтому пакеты design/video/marketing вынесены из `~/.claude/skills` в `~/.claude/skill-packs/` и подключены симлинками в `.claude/skills` тех проектов, которые их заказывают в `topics.json` (rightforms-app, cardloop, ai-video-editing, marketing). Проверка размера списка: `printf 'count the skill entries' | claude -p --model haiku --max-turns 1 --permission-mode bypassPermissions --setting-sources user,project` из нужного cwd. Было 179 → стало 49 (дом) / 80 (rightforms-app с пакетом).
- **Внешний CLI кокпита (`CLAUDE_CLI_PATH=~/.npm-global/bin/claude`) обновлять ТОЛЬКО так:** `npm i -g --prefix ~/.npm-global @anthropic-ai/claude-code@<ver>` и затем `node ~/.npm-global/lib/node_modules/@anthropic-ai/claude-code/install.cjs` (npm ≥ 11 блокирует postinstall, без второго шага бинарника нет и `claude` падает с «native binary not installed»). Голый `claude update` или `npm i -g` при активном nvm ставят копию в `~/.nvm/.../bin`, которую PATH не видит: так кокпит 2 недели сидел на 2.1.293 при «обновлённой» 2.1.304. Пока бинарник не установлен, каждая сессия кокпита падает — делать в тихое окно. Фоновый авто-апдейтер CLI по той же причине не может обновиться сам (npm 12 режет postinstall) и шумит «Auto-update failed … native binary … not downloaded» на каждом старте: выключен `DISABLE_AUTOUPDATER=1` в `env` user-settings (2026-10-20); версия меняется только ручной командой выше.

## spec-098 Forget: turn marks are the only safe cut points (2026-11-18)

- **A turn mark is written once per run id** (`turn_marks.record` is idempotent per `run_id`, and
  `engine` takes the id from `current_run(session_key)`, which is never cleared). A run site that
  does not stamp a FRESH run id before calling `run_engine` therefore records no mark for its
  turn: card runs reuse the card id, autonomous `bg` turns never pass `client.query`. "Forget
  from here" then refuses (`no_mark`) — keep it that way. Picking the previous mark instead cuts
  a turn the operator did not choose; `locate_cut` checks that the anchor sits inside the mark's
  run (by its `ts_end`, else by counting turn starts) for exactly this reason.
- **The mark must be taken BEFORE `client.query`.** The CLI writes `queue-operation enqueue` with
  the prompt text as the first line of the turn; a mark taken after it leaves the prompt in the
  kept prefix.
- **A cut shrinks a file every reader assumed append-only.** `history_index`, `transcript_stats`,
  the search indexer and the usage scanner all resume from a remembered offset/line count. They
  rebuild on a size change, but the cut also resets their state explicitly
  (`_ForgetState.transcript_cut`, `purge_search` dropping the transcript's `file_state`,
  `purge_usage_cut` setting `lines` back): a file that regrows past its old size before the next
  sweep would otherwise be read from the stale offset.
  The usage scanner can be MID-PARSE when the cut lands: its cursor write is a compare-and-set
  against the row it read (`usage_scanner._set_cursor`), and a file shorter than its cursor is
  re-read from line 0 (2026-11-19).
- **A process check matches the PROGRAM, never an argument.** Both writer checks refused a live
  delete because of the deleting agent's own command line: Claude's because the session id sat in
  a shell's script text, Codex's because `python3 check.py codex` passed the word `codex` as an
  argument (`_claude_runs_session`, `_codex_processes` look at argv[0] or the script an interpreter
  runs). A new provider's `busy_reason` must follow the same rule.
- **Residue windows must not come from text the cockpit injected.** The first prompt of every
  session carries the context pack (board, memory routes) and often system reminders; windows
  taken from them hit every timeline, audit log and other provider session of the cockpit (live
  2026-11-19: 21 false places for a one-turn Codex session, 32 for Grok, 0 real). `collect_held`
  strips `forget._NOISE_TAGS` from prompts before sampling; the prompt's own digests still use the
  full text. `<task-notification>` stays: it is the session's own sub-agent output.

## Wiping a whole project, not one session: three stores forget does not reach (2026-12-02)

- **Rotated sessions are invisible to forget.** `forget_claude.locate` returns `None` (→ 404) when the
  transcript and `<sid>/` are gone, and `TRANSCRIPT_RETENTION_DAYS` removes them on schedule. Their text
  still sits in `search.db`, `usage.db`, `timeline/`, `inbox/`, `audit/`. A project-level wipe needs its own
  pass: `DELETE FROM doc_rows/docs WHERE project_id=…` under `_get_search_lock()` with `secure_delete` +
  `wal_checkpoint(TRUNCATE)` + `VACUUM`, and it must run AFTER the files are gone. `search.py` re-indexes
  anything still on disk, so purging the index first only buys one scan cycle.
- **`secure_delete` must be ON for every writer, not just the purge (2026-12-18).** SQLite's
  `PRAGMA secure_delete` defaults to ON only where it was built with `SQLITE_SECURE_DELETE` (Debian/Ubuntu
  system SQLite). python.org, macOS and uv builds (3.14.8 ships SQLite 3.53.1) default it OFF: the indexer's
  later writes move cells that hold already-indexed text and leave stale copies in free pages, which the
  purge's own secure-delete never touches, so forgotten text stayed readable in the `search.db` bytes.
  `search.get_db` now turns it on; `test_secure_delete_is_what_removes_the_index_tokens` forces it OFF by
  default so it goes red on any build.
- **"Delete project" is a move, not a delete.** The trash route `shutil.move`s the cwd into `data/trash/`
  (+ sidecar JSON) and unbinds `topics.json`/`sessions.json`. The data survives until the trash entry is
  removed by hand.
- **The nightly journal re-publishes any non-private project.** `tools/daily-journal.py` (cron 03:30)
  summarises every topic without `"private": true` into `vault/Journal` (→ Syncthing, git push, restic) and
  Telegram. Set the flag before working on anything that must not spread; `topics.json` is hot-reloaded,
  and `load_projects()` is the check. `forget.residue_scan` only takes windows from a deleted session;
  for a marker regex use `rg -a` over `data/` and `~/.claude`.
- **The self-lifecycle hook matches text, not intent.** `guard-self-lifecycle.sh` blocks any Bash call whose text
  contains a stop/restart of the cockpit unit — including a heredoc that only WRITES a script for later. For a
  one-off maintenance window, write the script with the Write tool, `install` it, and run it as a transient unit
  (`systemd-run --on-calendar=…`), which lives outside the cockpit cgroup. Also: `pkill -f <pattern>` inside a Bash
  call matches the call's own `bash -c` line and kills it (exit 144) — use the PID from `pgrep -af`.

## spec-100: what the model is told, and where (2026-12-11)

- **The system prompt is recorded once per session.** `SystemPromptPreset.snapshot` is on by default
  (CLI ≥ 2.1.265): the CLI stores the prompt of a session's first request and re-sends it on every later
  request, resume included, until the session is compacted. Whatever `run_engine` appends on a later
  turn is ignored. Two consequences that were live bugs: the open-card list that used to sit in the
  append under "the live state" was frozen at session start, and the ultracode complement never
  followed its toggle. Rule: the append holds only what stays true for a session's life (`DEFAULT_NUDGE`,
  the delegation paragraph, `BOARD_PROTOCOL`, the browser/images/files hints). Anything that changes
  goes with the turn: queue a block in `engine._turn_context[session_key]` before `client.query()`, and
  the `UserPromptSubmit` hook hands it over as `additionalContext`. Do not "fix" this with
  `snapshot: False` — the frozen prompt is what keeps the cache prefix stable across the ~80 resumes a
  day a busy instance does; a prompt that changes with the board would re-read the whole context cold.
  A prompt rewrite reaches an existing session only after its next compaction or rotation.
- **"Told" means delivered.** `_board_told` and `_ultracode_told` are updated by the hook when it
  hands the blocks over (`_turn_commit`), not when `run_engine` queues them. A prompt the hook never
  fires for must leave the context owed. A fake SDK client in a test has to run the
  `UserPromptSubmit` hooks in its `query()` (as the CLI does) or the state it asserts on never moves.
- **Hooks outlive the run that created them.** `ClaudeAgentOptions.hooks` are bound when a client
  connects, and a live client serves many `run_engine` calls. A hook closure may capture the
  `session_key` and nothing that belongs to one turn — per-turn values are read from module state
  keyed by the session key at call time.
- **One contract for every sub-agent, delivered by the CLI.** `engine.SUBAGENT_CONTRACT` goes out as
  `--append-subagent-system-prompt` (`extra_args`), so the built-in `general-purpose` / `Explore` agents
  and nested agents get it too (forks do not: they share the parent's context). Role files hold only
  what is specific to the role. Do not paste the report rule back into a role file, and do not put a
  line cap or a "every N tool calls" cadence in any of them: the cap made the lead act on five lines and
  cut the reviewers' own `VERDICT` line; the cadence was choreography for something that has a reason
  (a run can be cut off), and the reason is what the contract now states.
- **A sub-agent's last message can be empty.** On the current models the closing words can go into a
  progress note (a `thinking` block) and the final `text` is empty, so the parent receives nothing.
  The `SubagentStop` hook (`engine._make_subagent_stop_hook`) sends such an agent back once;
  `stop_hook_active` on the second stop is what prevents a loop. It judges structure only (empty, or a
  short message ending on a colon or an ellipsis) — do not add wording heuristics to it.
- **Text between tool calls is not always `text`.** On Opus 5.5, Sonnet 5.5 and Fable a note longer
  than a sentence or two is a `thinking` block; the CLI asks for `thinking.display: "updates"`, under
  which a thinking block WITH text is such a note. The engine yields it as a `text` event flagged
  `note`. Opus 5.6 (CLI 2.1.354, 2026-12-21) went back to plain `text` blocks between tool calls (two
  live-smoke debugging turns: 9 text blocks, no thinking note), so `live_smoke` reports its notes
  check as SKIP on it — nothing is lost, the text renders as text. Every consumer that collects "the answer" (reconciler input, card sidecar, deferred result,
  background-run preview, `_transcript_tail`'s last agent message) must skip `note`; every consumer
  that renders must not. In the UI a note is a sealed fragment (`lib/progressNotes.ts`) — routing it
  through `reconcileFinalText` lets the next text block overwrite it. Behind a non-Claude backend a
  thinking block is the model's raw reasoning, not a note (`backend` gate; the history parser checks
  the line's `message.model`).
- **The CLI delivers most task notifications itself now.** `[auto-continue]` was written for a CLI
  that dropped a notification arriving mid-turn. On 2.1.332, of 478 notifications in eight days of
  cockpit sessions 186 opened a turn of their own (`type:user`, `origin.kind: "task-notification"`),
  241 were handed over mid-turn (`queued_command` attachment), 51 left no delivery record. The wake
  now asks the transcript first (`webapp._delivered_task_notifications`) and fires only for what it
  does not show as delivered. If wakes ever look missing, check the journal for
  `already reached the model (transcript)` before suspecting the monitors; if they look redundant
  again, a CLI bump changed one of the two record shapes — re-count with the snippet in the test
  module's docstring (`tests/test_wake_delivery.py`) against fresh transcripts.
- **Ultracode no longer pins effort.** Since CLI 2.1.284 `{"ultracode": true}` is "standing
  dynamic-workflow orchestration at any effort level". The engine passes `ULTRACODE_EFFORT` itself; with
  no `--effort` the turn ran at the CLI's default for the model while the cockpit said xhigh.
- **Stopping a background task does not need the model.** `ClaudeSDKClient.stop_task(task_id)` ends a
  sub-agent in ~0.1 s and the stream reports `task_updated killed` + a `stopped` notification. The
  Stop-agents button uses it when the session has a live client and falls back to the old synthetic
  "call TaskStop" instruction per id the CLI refuses (a Workflow row is registered under the tool's
  task id, which the CLI may not accept).
- **How to see what the model actually gets.** Point a throwaway run at a local endpoint that records
  the request and answers 400: wrap the bundled CLI in a script that exports
  `ANTHROPIC_BASE_URL=http://127.0.0.1:<port>` and set `CLAUDE_CLI_PATH` to it for one
  `engine.run_engine(..., ephemeral=True)` call (stub `engine.audit` and `append_usage_ledger`). The
  body has the system blocks, the first user message (CLAUDE.md, memory, git status), the tools and
  the request parameters; an interactive `claude` under `script(1)` with the same variable gives the
  terminal's side. Never log the request headers (they carry the OAuth token). Delete the probe
  sessions from `~/.claude/projects/<slug>/` afterwards.
- **`showThinkingSummaries` turns reasoning into notes.** The engine treats a thinking block with text
  as a progress note because under the CLI's default display that is what it is. An operator who
  switches thinking summaries on (user or project settings) gets the summaries in the chat as notes
  too — which is what the setting asks for, but it is why a chat can suddenly narrate its reasoning.
  `PROGRESS_NOTES=0` hides both.
- **A wake waits for the model to answer.** A delivery line in the transcript does not prove the model
  acted on it (the process can die right after the hand-over), and a Monitor's progress events travel
  the same way as its completion. So `_delivered_task_notifications` counts only a notification with a
  terminal `<status>`, and a completion is "told" only once an assistant line follows the delivery;
  until then it stays pending and is looked at again every debounce, and after
  `WAKE_CONFIRM_MAX_SEC` (300) it is woken for. Measured on 918 notifications: delivery lands within
  0.1 s of the monitor flip, so the slack for "this delivery belongs to this completion" is 15 s, not
  minutes — a wider one lets a resumed agent's previous stop pass for its next.
- **A hand-typed card has no id.** `board._parse_tasks` gives a card without an `ops:<id>` marker a new
  random id on every read and nothing writes it back. Anything that compares two reads of the board
  must key such a card by its text (`board.open_cards` flags it `stable_id: False`;
  `engine._board_card_key`), or every turn reports it closed and added again.
