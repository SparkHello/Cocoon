import { describe, expect, it } from 'vitest'
import { buildWatchCorrection, correctionWatchSeconds, nextPolicyDirection } from './feedbackLogic'

describe('feedback loop state', () => {
  it('keeps policy actions exclusive and toggles the selected action to clear', () => {
    expect(nextPolicyDirection(null, 'more')).toBe('more')
    expect(nextPolicyDirection('more', 'less')).toBe('less')
    expect(nextPolicyDirection('less', 'less')).toBe('clear')
    expect(nextPolicyDirection('block', 'clear')).toBe('clear')
  })

  it('builds an auditable manual correction that supersedes the estimate', () => {
    expect(buildWatchCorrection({
      observationId: 'auto-watch-id',
      duration: 600,
      estimatedSeconds: 120,
      choice: 0.5,
      runId: 'run-id',
    })).toEqual({
      run_id: 'run-id',
      self_report: 'correction',
      supersedes: 'auto-watch-id',
      watch_seconds: 300,
      duration: 600,
      signal_quality: 1,
      attribution_confidence: 1,
    })
    expect(buildWatchCorrection({ duration: 600, estimatedSeconds: 120, choice: 'accurate', runId: 'run-id' })).toBeNull()
  })

  it('maps all correction choices to bounded seconds', () => {
    expect(correctionWatchSeconds(600, 1, 100)).toBe(600)
    expect(correctionWatchSeconds(600, 0.5, 100)).toBe(300)
    expect(correctionWatchSeconds(600, 0.05, 100)).toBe(30)
    expect(correctionWatchSeconds(600, 'accurate', 123.4)).toBe(123)
  })
})
