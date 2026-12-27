// spec-089 §5: local CLI commands. These are handled entirely inside the bundled CLI's own
// process (goal memory, context clear, compaction, model/effort switch, MCP inspection) — they
// never touch the SDK conversation. The CLI reads them from stdin between tool calls, so they
// only take effect at a turn boundary; a Stop-hook loop (/goal) never yields one on its own.
// ChatTab offers the urgent-send path (interrupt + head-of-queue) for them instead of the ordinary
// steer/queue when a turn is active — `offersUrgent` says for which engines.
import { isCompactCommand } from './lib/compaction';

export const LOCAL_CLI_COMMANDS = ['/goal', '/clear', '/compact', '/model', '/effort', '/mcp'];

/** True if `text` starts with one of LOCAL_CLI_COMMANDS as its own token (case-insensitive,
 * exact match on the first whitespace-delimited word — `/goals` is NOT `/goal`). */
export function isLocalCliCommand(text: string): boolean {
  const first = text.trim().split(/\s+/, 1)[0]?.toLowerCase() ?? '';
  return LOCAL_CLI_COMMANDS.includes(first);
}

/** spec-102: interrupt-and-send is offered only for commands the engine has. `/compact` wherever
 *  the engine can compact; the others exist in Claude's own harness alone (`adapter: false`). */
export function offersUrgent(text: string, engine: { adapter: boolean; compact: boolean }): boolean {
  if (!isLocalCliCommand(text)) return false;
  // `/compact` is matched as the server matches it (case-sensitive).
  return isCompactCommand(text) ? engine.compact : !engine.adapter;
}
