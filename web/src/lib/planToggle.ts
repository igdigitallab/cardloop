/** The Plan toggle of a chat. A message goes out in the mode its window shows, so a toggle that switched
 *  itself off would let that message change files before any plan is approved (GitHub #40). What it shows
 *  is therefore settled by two things only. First the operator's choice in this window, for as long as the
 *  server does not know it. Then the server's word: what the operator last said about this chat on any
 *  device, with a message (said when it is sent, not when it runs) or by approving a plan. */

export interface PlanWord {
  open: boolean
  /** Orders the words: an answer that comes late brings an older one. */
  n: number
  /** The messages and approvals up to this word, the last few; the last one said it. */
  said: string[]
}

interface Toggle {
  word?: PlanWord
  /** Chosen here. `sentAs`: and sent with this message. */
  own?: { on: boolean; sentAs?: string }
  /** The plan approved in this window. */
  approved?: string
}

type Store = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>

export class PlanToggles {
  private readonly known = new Map<string, Toggle>()

  /** `stores`: where the toggles outlive a reload, as the drafts do. The window's own store comes first, the
   *  one all windows of the browser share is for a window that has none yet. */
  constructor(private readonly stores: () => Store[]) {}

  shown(key: string): boolean {
    const { own, word } = this.of(key)
    return own?.on ?? word?.open ?? false
  }

  clicked(key: string, on: boolean): void {
    this.of(key).own = { on }
    this.keep(key)
  }

  sent(key: string, on: boolean, msgId: string): void {
    this.of(key).own = { on, sentAs: msgId }
    this.keep(key)
  }

  /** Approved in this window: the operator is done planning here, whatever they were writing. */
  approved(key: string, planId: string): void {
    const toggle = this.of(key)
    toggle.own = undefined
    toggle.approved = planId
    this.keep(key)
  }

  /** `writing`: a message is being written here. If it was begun with the toggle on, it goes out so. */
  heard(key: string, word: PlanWord, writing: boolean): void {
    const toggle = this.of(key)
    if (toggle.word && word.n <= toggle.word.n) return
    const shown = this.shown(key)
    toggle.word = word
    const { own } = toggle
    // The server knows the choice by now, or somebody has asked for a plan since it was made.
    if (own && ((own.sentAs && word.said.includes(own.sentAs)) || (!own.on && word.open))) toggle.own = undefined
    const approvedHere = !!toggle.approved && word.said[word.said.length - 1] === toggle.approved
    if (writing && !approvedHere && shown && !this.shown(key)) toggle.own = { on: true }
    this.keep(key)
  }

  private of(key: string): Toggle {
    let toggle = this.known.get(key)
    if (!toggle) {
      toggle = this.kept(key)
      this.known.set(key, toggle)
    }
    return toggle
  }

  private kept(key: string): Toggle {
    try {
      for (const store of this.stores()) {
        const text = store.getItem(key)
        if (!text) continue
        const { on, own } = JSON.parse(text) as { on?: boolean; own?: Toggle['own'] }
        // `1` or `0` is what earlier versions kept. A word is kept without its number: any real one is newer.
        if (on === undefined && !own) return { own: { on: text === '1' } }
        return own ? { own } : { word: { open: !!on, n: 0, said: [] } }
      }
    } catch { /* storage unavailable, or not ours */ }
    return {}
  }

  private keep(key: string): void {
    const { own } = this.of(key)
    try {
      for (const store of this.stores()) store.setItem(key, JSON.stringify(own ? { own } : { on: this.shown(key) }))
    } catch { /* storage unavailable */ }
  }
}

export const planToggles = new PlanToggles(() => [sessionStorage, localStorage])
