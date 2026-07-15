import type { ClientEvent } from './types'

const STORAGE_KEY = 'bililens:pending-events'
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
const fixtureMode = () => localStorage.getItem('bililens:fixture-mode') === 'true'
const signalSyncError = () => {
  if (Date.now() - lastErrorSignal < 60_000) return
  lastErrorSignal = Date.now()
  window.dispatchEvent(new CustomEvent('bililens:event-sync-error'))
}

export function enqueueEvent(impressionId: string, eventType: string, metadata: Record<string, unknown> = {}) {
  if (fixtureMode()) return
  queue.push({
    event_id: eventId(),
    impression_id: impressionId,
    event_type: eventType,
    client_ts: new Date().toISOString(),
    metadata,
  })
  save()
  if (queue.length >= 12) void flushEvents()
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
      errors?: Array<{ event_id?: string }>
    }
    const failed = new Set((result.errors || []).map((item) => item.event_id).filter(Boolean))
    const attempted = new Set(batch.map((item) => item.event_id))
    queue = queue.filter((item) => !attempted.has(item.event_id) || failed.has(item.event_id))
    save()
    if (failed.size) signalSyncError()
  } catch {
    // Keep the idempotent batch locally; the next flush retries it.
    signalSyncError()
  } finally {
    flushing = false
  }
}

export const pendingEventCount = () => queue.length

window.setInterval(() => void flushEvents(), 15_000)
window.addEventListener('pagehide', () => void flushEvents(true))
document.addEventListener('visibilitychange', () => {
  if (document.hidden) void flushEvents(true)
})
