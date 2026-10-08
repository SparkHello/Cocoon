const STORAGE_KEY = 'cocoon:satisfaction-prompts:v1'
const DAILY_LIMIT = 3

interface PromptLedger {
  day: string
  count: number
  handled: string[]
}

export function shanghaiDayKey(date = new Date()): string {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(date)
  const value = (type: string) => parts.find((part) => part.type === type)?.value || ''
  return `${value('year')}-${value('month')}-${value('day')}`
}

export function stableSampleEligible(impressionId: string, percent = 20): boolean {
  let hash = 2166136261
  for (let index = 0; index < impressionId.length; index += 1) {
    hash ^= impressionId.charCodeAt(index)
    hash = Math.imul(hash, 16777619)
  }
  return (hash >>> 0) % 100 < Math.max(0, Math.min(100, percent))
}

function readLedger(storage: Pick<Storage, 'getItem'>, day: string): PromptLedger {
  try {
    const parsed = JSON.parse(storage.getItem(STORAGE_KEY) || '{}') as Partial<PromptLedger>
    if (parsed.day === day) {
      return {
        day,
        count: Math.max(0, Number(parsed.count) || 0),
        handled: Array.isArray(parsed.handled) ? parsed.handled.map(String) : [],
      }
    }
  } catch {
    // A damaged local ledger should only reset prompting for the current day.
  }
  return { day, count: 0, handled: [] }
}

export function claimSatisfactionPrompt(input: {
  impressionId: string
  ambiguous: boolean
  now?: Date
  storage?: Pick<Storage, 'getItem' | 'setItem'>
}): boolean {
  const storage = input.storage || window.localStorage
  const day = shanghaiDayKey(input.now)
  const ledger = readLedger(storage, day)
  if (
    ledger.count >= DAILY_LIMIT
    || ledger.handled.includes(input.impressionId)
    || (!input.ambiguous && !stableSampleEligible(input.impressionId))
  ) return false
  const next: PromptLedger = {
    day,
    count: ledger.count + 1,
    handled: [...ledger.handled, input.impressionId].slice(-200),
  }
  storage.setItem(STORAGE_KEY, JSON.stringify(next))
  return true
}

export const satisfactionPromptDailyLimit = DAILY_LIMIT
