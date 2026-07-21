import type { ClientEvent, VerifiedInteractionType } from './types'

const STORAGE_KEY = 'cocoon:pending-events'
const ENDPOINT = '/api/events/batch'
let queue: ClientEvent[] = []
let flushing = false
let lastErrorSignal = 0

try {
  const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]')
  if (Array.isArray(saved)) queue = saved.slice(-200)
} catch {
  queue = []
}

const save = () => localStorage.setItem(STORAGE_KEY, JSON.stringify(queue.slice(-200)))
const eventId = () => crypto.randomUUID?.() || `evt-${Date.now()}-${Math.random().toString(16).slice(2)}`
const fixtureMode = () => localStorage.getItem('cocoon:fixture-mode') === 'true'
const signalSyncError = () => {
  if (Date.now() - lastErrorSignal < 60_000) return
  lastErrorSignal = Date.now()
  window.dispatchEvent(new CustomEvent('cocoon:event-sync-error'))
}

export interface EventSyncError {
  event_id?: string
  error?: string
  retryable?: boolean
}

export interface EventSyncResult {
  attemptedIds: string[]
  errors: EventSyncError[]
}

export function enqueueEvent(impressionId: string, eventType: string, metadata: Record<string, unknown> = {}) {
  if (fixtureMode()) return undefined
  const id = eventId()
  queue.push({
    event_id: id,
    impression_id: impressionId,
    event_type: eventType,
    client_ts: new Date().toISOString(),
    metadata,
  })
  save()
  if (queue.length >= 12) void flushEvents()
  return id
}

export async function flushEvents(beacon = false) {
  if (!queue.length || flushing) return
  const batch = [...queue]
  const payload = JSON.stringify({ events: batch })
  if (beacon && navigator.sendBeacon) {
    const accepted = navigator.sendBeacon(ENDPOINT, new Blob([payload], { type: 'application/json' }))
    // sendBeacon only confirms that the browser queued the request. Keep the
    // local copy until a later fetch receives the server's per-event result;
    // duplicate retries are safe because event_id is idempotent.
    if (!accepted) signalSyncError()
    return
  }
  flushing = true
  try {
    const response = await fetch(ENDPOINT, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: payload,
      keepalive: true,
    })
    if (!response.ok) {
      signalSyncError()
      return
    }
    const result = await response.json() as {
      errors?: EventSyncError[]
    }
    const errors = result.errors || []
    // Older servers did not expose retryability, so keep those failures for
    // compatibility. Contract/validation rejections from newer servers are
    // permanent and must not poison the offline queue forever.
    const retryable = new Set(
      errors
        .filter((item) => item.retryable !== false)
        .map((item) => item.event_id)
        .filter(Boolean),
    )
    const attempted = new Set(batch.map((item) => item.event_id))
    queue = queue.filter((item) => !attempted.has(item.event_id) || retryable.has(item.event_id))
    save()
    window.dispatchEvent(new CustomEvent<EventSyncResult>('cocoon:event-sync-result', {
      detail: { attemptedIds: [...attempted], errors },
    }))
    if (errors.length) signalSyncError()
  } catch {
    // Keep the idempotent batch locally; the next flush retries it.
    signalSyncError()
  } finally {
    flushing = false
  }
}

export const pendingEventCount = () => queue.length

export function overlayPendingInteractions(
  bvid: string,
  active: VerifiedInteractionType[],
): VerifiedInteractionType[] {
  const allowed = new Set<VerifiedInteractionType>(['LIKE', 'COIN', 'FAVORITE', 'COMMENT', 'FOLLOW', 'TRIPLE', 'VOTE'])
  const components = new Set<VerifiedInteractionType>(['LIKE', 'COIN', 'FAVORITE'])
  const next = new Set(active)
  for (const event of queue) {
    const type = event.event_type.toUpperCase() as VerifiedInteractionType
    if (!allowed.has(type) || String(event.metadata.bvid || '') !== bvid) continue
    const delta = Number(event.metadata.delta ?? 1)
    if (delta === -1) {
      next.delete(type)
      continue
    }
    if (type === 'TRIPLE') components.forEach((component) => next.delete(component))
    if (components.has(type)) next.delete('TRIPLE')
    next.add(type)
  }
  return [...next]
}

window.setInterval(() => void flushEvents(), 15_000)
window.addEventListener('pagehide', () => void flushEvents(true))
document.addEventListener('visibilitychange', () => {
  if (document.hidden) void flushEvents(true)
})
