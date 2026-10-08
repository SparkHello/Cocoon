export type PolicyDirection = 'more' | 'less' | 'block' | 'clear'
export type CorrectionChoice = 1 | 0.5 | 0.05 | 'accurate'

export function nextPolicyDirection(
  current: Exclude<PolicyDirection, 'clear'> | null,
  clicked: PolicyDirection,
): PolicyDirection {
  return clicked !== 'clear' && current === clicked ? 'clear' : clicked
}

export function correctionWatchSeconds(duration: number, choice: CorrectionChoice, estimated: number): number {
  return choice === 'accurate'
    ? Math.max(0, Math.round(estimated))
    : Math.max(0, Math.round(duration * choice))
}

export function buildWatchCorrection(input: {
  observationId?: string
  duration: number
  estimatedSeconds: number
  choice: CorrectionChoice
  runId: string
}): Record<string, unknown> | null {
  if (input.choice === 'accurate' || !input.observationId) return null
  return {
    run_id: input.runId,
    self_report: 'correction',
    supersedes: input.observationId,
    watch_seconds: correctionWatchSeconds(input.duration, input.choice, input.estimatedSeconds),
    duration: input.duration,
    signal_quality: 1,
    attribution_confidence: 1,
  }
}
