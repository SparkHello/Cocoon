import { enqueueEvent } from './eventQueue'

// 离开时长只归因到最近一次点击，宁可放弃也不错误归因，
// 与后端历史归因"绝不按 bvid 扇出"的口径一致。
const ARM_WINDOW_MS = 20_000
const MIN_AWAY_MS = 30_000
const AWAY_SLACK_SECONDS = 120
const AUTO_SIGNAL_QUALITY = 0.42
// 离开明显超过视频时长时，"看完"与"被打断"无法区分，进一步降权。
const AMBIGUOUS_SIGNAL_QUALITY = 0.315
const FINISH_TOLERANCE = 1.15
const FINISH_SLACK_SECONDS = 30
const AUTO_ATTRIBUTION_CONFIDENCE = 0.7

interface PendingEstimate {
  impressionId: string
  bvid: string
  runId: string
  position: number
  duration: number
  clickedAt: number
  hiddenAt: number | null
}

let pending: PendingEstimate | null = null

export function armWatchEstimate(input: {
  impressionId: string
  bvid: string
  runId: string
  position: number
  duration: number
}) {
  if (input.duration <= 0) return
  pending = { ...input, clickedAt: Date.now(), hiddenAt: null }
}

// 手动自报后解除武装，避免同一次点击自动估算再补一条重复观测。
export function disarmWatchEstimate(impressionId: string) {
  if (pending?.impressionId === impressionId) pending = null
}

function settle() {
  if (!pending || pending.hiddenAt === null) return
  const current = pending
  const hiddenAt = pending.hiddenAt
  pending = null
  const awayMs = Date.now() - hiddenAt
  if (awayMs < MIN_AWAY_MS) return
  const awaySeconds = Math.round(awayMs / 1000)
  if (awaySeconds > current.duration * 1.5 + AWAY_SLACK_SECONDS) return
  const watchSeconds = Math.min(awaySeconds, current.duration)
  const ambiguousFinish =
    awaySeconds > current.duration * FINISH_TOLERANCE + FINISH_SLACK_SECONDS
  const observationId = enqueueEvent(current.impressionId, 'WATCH', {
    watch_seconds: watchSeconds,
    duration: current.duration,
    run_id: current.runId,
    bvid: current.bvid,
    position: current.position,
    self_report: 'auto_away',
    away_seconds: awaySeconds,
    signal_quality: ambiguousFinish ? AMBIGUOUS_SIGNAL_QUALITY : AUTO_SIGNAL_QUALITY,
    attribution_confidence: AUTO_ATTRIBUTION_CONFIDENCE,
    estimate_ambiguous: ambiguousFinish,
  })
  window.dispatchEvent(
    new CustomEvent('cocoon:watch-estimated', {
      detail: {
        impressionId: current.impressionId,
        watchSeconds,
        duration: current.duration,
        watchObservationId: observationId,
        ambiguous: ambiguousFinish,
      },
    }),
  )
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    if (!pending || pending.hiddenAt !== null) return
    if (Date.now() - pending.clickedAt > ARM_WINDOW_MS) {
      pending = null
      return
    }
    pending.hiddenAt = Date.now()
  } else {
    settle()
  }
})
