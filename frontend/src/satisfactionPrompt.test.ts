import { describe, expect, it } from 'vitest'
import {
  claimSatisfactionPrompt,
  satisfactionPromptDailyLimit,
  shanghaiDayKey,
  stableSampleEligible,
} from './satisfactionPrompt'

function memoryStorage() {
  const values = new Map<string, string>()
  return {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value) },
  }
}

describe('satisfaction prompt sampling', () => {
  it('uses a deterministic 20 percent impression sample', () => {
    const first = Array.from({ length: 100 }, (_, index) => stableSampleEligible(`imp-${index}`))
    const second = Array.from({ length: 100 }, (_, index) => stableSampleEligible(`imp-${index}`))
    expect(second).toEqual(first)
    expect(first.filter(Boolean).length).toBeGreaterThanOrEqual(12)
    expect(first.filter(Boolean).length).toBeLessThanOrEqual(28)
  })

  it('lets ambiguous estimates bypass sampling but never the daily cap', () => {
    const storage = memoryStorage()
    const now = new Date('2026-08-24T04:00:00.000Z')
    const results = Array.from({ length: satisfactionPromptDailyLimit + 2 }, (_, index) => (
      claimSatisfactionPrompt({ impressionId: `ambiguous-${index}`, ambiguous: true, now, storage })
    ))
    expect(results).toEqual([true, true, true, false, false])
  })

  it('counts a displayed/dismissed prompt once and never repeats an impression', () => {
    const storage = memoryStorage()
    const input = { impressionId: 'same-impression', ambiguous: true, storage }
    expect(claimSatisfactionPrompt(input)).toBe(true)
    expect(claimSatisfactionPrompt(input)).toBe(false)
  })

  it('resets at the Shanghai natural-day boundary', () => {
    const storage = memoryStorage()
    const before = new Date('2026-08-24T15:59:59.000Z')
    const after = new Date('2026-08-24T16:00:01.000Z')
    expect(shanghaiDayKey(before)).toBe('2026-08-24')
    expect(shanghaiDayKey(after)).toBe('2026-08-25')
    expect(claimSatisfactionPrompt({ impressionId: 'imp', ambiguous: true, now: before, storage })).toBe(true)
    expect(claimSatisfactionPrompt({ impressionId: 'imp', ambiguous: true, now: after, storage })).toBe(true)
  })
})
