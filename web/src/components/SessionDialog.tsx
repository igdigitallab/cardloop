import { useId } from 'react'
import { t } from '../i18n'
import { compactDisabledReason, fill } from '../lib/contextMeter'
import { Modal, ModalHead } from './Modal'

/** "Compact or start over" (spec-102 §7.3), the same three choices on every engine. The callbacks
 *  only report the choice: the caller closes the dialog. */
export interface SessionDialogProps {
  /** Display name of the engine, only ever used inside sentences. */
  engine: string
  /** `context_tokens` of the chat; 0 = no session, null = not measured. */
  tokens: number | null
  /** A turn (or a compaction) is running. */
  running: boolean
  /** A reset request is in flight: every choice waits. */
  busy: boolean
  /** The chat runs on the local backend: no handoff digest. */
  local: boolean
  /** The engine's `compact` capability. */
  compactSupported: boolean
  onCompact: () => void
  onHandoff: () => void
  onBlank: () => void
  onClose: () => void
}

function Choice({ kind, name, hint, disabled, onClick }: {
  kind: 'primary' | 'secondary'
  name: string
  hint: string
  disabled: boolean
  onClick: () => void
}) {
  const id = useId()
  return (
    <button type="button" className={`btn btn-${kind} ctx-choice`} disabled={disabled} onClick={onClick}
            aria-labelledby={`${id}-name`} aria-describedby={`${id}-hint`}>
      <strong id={`${id}-name`}>{name}</strong>
      <span className="ctx-choice-hint" id={`${id}-hint`}>{hint}</span>
    </button>
  )
}

export function SessionDialog({
  engine, tokens, running, busy, local, compactSupported, onCompact, onHandoff, onBlank, onClose,
}: SessionDialogProps) {
  const waiting = busy ? t['context.disabled_busy'] : null
  const noCompact = waiting ?? compactDisabledReason({ running, tokens, supported: compactSupported })
  return (
    <Modal onClose={onClose} className="ctx-dialog">
      <div className="ctx-dialog-wrap" data-testid="session-dialog">
        <ModalHead title={t['context.dialog_title']} onClose={onClose} />
        <div className="run-modal-body">
          <div className="ctx-choices">
            <Choice kind="primary" name={t['context.dialog_compact']}
                    hint={noCompact ?? fill(t['context.dialog_compact_hint'], { engine })}
                    disabled={noCompact != null} onClick={onCompact} />
            <Choice kind="secondary" name={t['context.dialog_handoff']}
                    hint={waiting ?? (local ? t['context.dialog_handoff_local'] : t['context.dialog_handoff_hint'])}
                    disabled={busy || local} onClick={onHandoff} />
            <Choice kind="secondary" name={t['context.dialog_blank']}
                    hint={waiting ?? t['context.dialog_blank_hint']}
                    disabled={busy} onClick={onBlank} />
          </div>
          <div className="ctx-dialog-foot">
            <button type="button" className="btn btn-secondary" onClick={onClose}>{t['common.cancel']}</button>
          </div>
        </div>
      </div>
    </Modal>
  )
}
