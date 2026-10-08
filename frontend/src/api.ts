import {
  fixtureFeed,
  fixtureHealth,
  fixtureMetrics,
  fixtureParse,
  fixturePreferences,
  fixtureQuestion,
  fixtureRollbackPreview,
} from './fixtures'
import type {
  AnomalyQuestion,
  FeedCandidate,
  FeedFilterStatus,
  FeedRun,
  ManualPreferenceInput,
  Metrics,
  ParsedInstruction,
  PreferenceCollection,
  RollbackPreview,
  SystemHealth,
  VerifiedInteractionType,
} from './types'

const API = '/api'
const FIXTURE_KEY = 'cocoon:fixture-mode'

export const fixtureMode = () => localStorage.getItem(FIXTURE_KEY) === 'true'
export const setFixtureMode = (enabled: boolean) => localStorage.setItem(FIXTURE_KEY, String(enabled))

class ApiError extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

async function request<T>(path: string, init?: RequestInit, timeoutMs = 9_000): Promise<T> {
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), timeoutMs)
  try {
    const headers: Record<string, string> = { ...(init?.headers as Record<string, string> || {}) }
    if (init?.body) headers['Content-Type'] = 'application/json'
    const response = await fetch(`${API}${path}`, {
      ...init,
      signal: controller.signal,
      headers,
    })
    if (!response.ok) {
      const detail = await response.text().catch(() => '')
      throw new ApiError(detail || `请求失败（${response.status}）`, response.status)
    }
    return await response.json() as T
  } finally {
    window.clearTimeout(timer)
  }
}

const str = (value: unknown, fallback = '') => typeof value === 'string' ? value : fallback
const idstr = (value: unknown, fallback = '') => typeof value === 'string' || typeof value === 'number' ? String(value) : fallback
const num = (value: unknown, fallback = 0) => typeof value === 'number' && Number.isFinite(value) ? value : fallback
const rec = (value: unknown): Record<string, unknown> => value && typeof value === 'object' ? value as Record<string, unknown> : {}
const iso = (value: unknown, fallback = new Date().toISOString()) => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    const date = new Date(value < 10_000_000_000 ? value * 1_000 : value)
    return Number.isNaN(date.getTime()) ? fallback : date.toISOString()
  }
  if (typeof value === 'string' && value) {
    const numeric = Number(value)
    const date = Number.isFinite(numeric) && numeric > 0
      ? new Date(numeric < 10_000_000_000 ? numeric * 1_000 : numeric)
      : new Date(value)
    return Number.isNaN(date.getTime()) ? fallback : date.toISOString()
  }
  return fallback
}

const safeUrl = (value: unknown, bvid: string) => {
  const url = str(value, `https://www.bilibili.com/video/${bvid}`)
  return /^https?:\/\//i.test(url) ? url : `https://www.bilibili.com/video/${bvid}`
}

function normalizeCandidate(rawValue: unknown, index: number): FeedCandidate {
  const raw = rec(rawValue)
  const video = rec(raw.video)
  const owner = rec(video.owner ?? raw.owner)
  const ranker = rec(raw.ranker)
  const rankerName = str(ranker.source ?? raw.ranker).toLowerCase()
  const bvid = str(video.bvid ?? raw.bvid, `unknown-${index}`)
  const tagsRaw = video.tags ?? raw.tags
  const tags = Array.isArray(tagsRaw)
    ? tagsRaw.map((tag) => typeof tag === 'string' ? tag : str(rec(tag).name)).filter(Boolean)
    : []
  const position = typeof raw.position === 'number' ? raw.position + 1 : index + 1
  const officialPosition = typeof (ranker.official_position ?? raw.official_position) === 'number'
    ? num(ranker.official_position ?? raw.official_position) + 1
    : undefined
  const reason = str(ranker.reason ?? raw.reason ?? raw.why, raw.exploration === true ? '来自基础分前 70% 的探索候选' : '来自本次候选集')
  const allowedInteractions = new Set<VerifiedInteractionType>(['LIKE', 'COIN', 'FAVORITE', 'COMMENT', 'FOLLOW', 'TRIPLE', 'VOTE'])
  const activeRaw = raw.active_interactions ?? raw.activeInteractions
  const activeInteractions = Array.isArray(activeRaw)
    ? activeRaw.map((value) => String(value).toUpperCase() as VerifiedInteractionType).filter((value) => allowedInteractions.has(value))
    : []
  return {
    impressionId: str(raw.impression_id ?? raw.impressionId, `${bvid}-${Date.now()}-${index}`),
    bvid,
    cid: idstr(video.cid ?? raw.cid) || undefined,
    title: str(video.title ?? raw.title, '标题暂未加载'),
    upName: str(owner.name ?? video.up_name ?? raw.up_name ?? raw.author, '未知 UP'),
    upMid: idstr(owner.mid ?? video.up_mid ?? video.owner_mid ?? raw.owner_mid) || undefined,
    duration: num(video.duration ?? raw.duration),
    coverUrl: str(video.pic ?? video.cover_url ?? raw.pic ?? raw.cover_url) || undefined,
    url: safeUrl(video.url ?? raw.url, bvid),
    source: raw.exploration === true
      ? '探索位'
      : rankerName === 'mine'
        ? 'Cocoon 重排'
        : rankerName === 'bili'
          ? reason.startsWith('明确偏好') || (officialPosition !== undefined && officialPosition !== position) ? '首页筛选' : '首页原序'
          : str(video.source ?? raw.source, '首页候选'),
    reason,
    category: str(video.category ?? video.tname ?? raw.category ?? raw.tname) || undefined,
    tags,
    // The database keeps zero-based positions; the product UI is one-based.
    position,
    officialPosition,
    modelPosition: typeof (ranker.model_position ?? raw.model_position ?? raw.position) === 'number'
      ? num(ranker.model_position ?? raw.model_position ?? raw.position) + 1
      : undefined,
    score: num(ranker.score ?? raw.score) || undefined,
    activeInteractions,
  }
}

function normalizeFilterStatus(rawValue: unknown): FeedFilterStatus | undefined {
  const raw = rec(rawValue)
  if (!Object.keys(raw).length) return undefined
  const reasonsRaw = raw.reasons ?? raw.rules ?? raw.labels
  return {
    state: str(raw.state, 'not_applied'),
    removed: num(raw.removed ?? raw.filtered_count ?? raw.filteredCount),
    remaining: typeof (raw.remaining ?? raw.remaining_count ?? raw.remainingCount) === 'number'
      ? num(raw.remaining ?? raw.remaining_count ?? raw.remainingCount)
      : undefined,
    activeCount: typeof (raw.active_count ?? raw.activeCount ?? raw.rule_count ?? raw.ruleCount) === 'number'
      ? num(raw.active_count ?? raw.activeCount ?? raw.rule_count ?? raw.ruleCount)
      : undefined,
    matched: typeof raw.matched === 'number' ? num(raw.matched) : undefined,
    reordered: typeof raw.reordered === 'boolean' ? raw.reordered : undefined,
    policyAdjusted: typeof (raw.policy_adjusted ?? raw.policyAdjusted) === 'boolean'
      ? Boolean(raw.policy_adjusted ?? raw.policyAdjusted)
      : undefined,
    displayed: typeof raw.displayed === 'number' ? num(raw.displayed) : undefined,
    backfilled: typeof raw.backfilled === 'number' ? num(raw.backfilled) : undefined,
    shortfall: typeof raw.shortfall === 'number' ? num(raw.shortfall) : undefined,
    persistentCount: typeof (raw.persistent_count ?? raw.persistentCount) === 'number'
      ? num(raw.persistent_count ?? raw.persistentCount)
      : undefined,
    nextRunCount: typeof (raw.next_run_count ?? raw.nextRunCount) === 'number'
      ? num(raw.next_run_count ?? raw.nextRunCount)
      : undefined,
    semanticState: str(raw.semantic_state ?? raw.semanticState) || undefined,
    reasons: Array.isArray(reasonsRaw)
      ? reasonsRaw.map((value) => typeof value === 'string' ? value : str(rec(value).label ?? rec(value).reason)).filter(Boolean)
      : str(raw.reason) ? [str(raw.reason)] : [],
  }
}

function normalizeFeed(rawValue: unknown): FeedRun {
  const raw = rec(rawValue)
  const items = Array.isArray(raw.candidates) ? raw.candidates : Array.isArray(raw.items) ? raw.items : []
  const provider = rec(raw.provider_status ?? raw.provider)
  return {
    runId: str(raw.run_id ?? raw.runId, `run-${Date.now()}`),
    mode: str(raw.mode, 'shadow'),
    algorithmVersion: str(raw.algorithm_version ?? raw.algorithmVersion, 'unknown'),
    randomSeed: num(raw.seed ?? raw.random_seed ?? raw.randomSeed) || undefined,
    createdAt: iso(raw.created_at ?? raw.createdAt),
    candidates: items.map(normalizeCandidate),
    provider: (() => {
      const circuit = rec(provider.circuit)
      return {
        state: str(circuit.state ?? provider.state ?? provider.status, 'healthy'),
        label: str(provider.label) || undefined,
        reason: str(provider.reason) || undefined,
        pausedUntil: iso(circuit.paused_until ?? circuit.pausedUntil ?? provider.paused_until ?? provider.pausedUntil, '') || undefined,
        riskCount7d: num(circuit.risk_count_7d ?? circuit.riskCount7d ?? provider.risk_count_7d ?? provider.riskCount7d),
        source: str(provider.source ?? provider.name) || undefined,
      }
    })(),
    filterStatus: normalizeFilterStatus(raw.filter_status ?? raw.filterStatus ?? provider.filter_status ?? provider.filterStatus),
  }
}

function normalizeInstruction(rawValue: unknown): ParsedInstruction {
  const raw = rec(rawValue)
  const fallbackLifecycle = str(raw.lifecycle) === 'next_run' ? 'next_feed' : 'long_term'
  const actions = Array.isArray(raw.actions) ? raw.actions.map((value, index) => {
    const action = rec(value)
    const direction = str(action.direction ?? action.polarity) === 'negative' ? 'negative' : 'positive'
    const target = str(action.target ?? action.scope_value, '未识别主题')
    const lifecycle = str(action.lifecycle) === 'next_feed' || fallbackLifecycle === 'next_feed' ? 'next_feed' : 'long_term'
    return {
      actionId: str(action.action_id ?? action.actionId, `action-${index}`),
      direction,
      target,
      lifecycle,
      summary: str(action.summary, `${direction === 'negative' ? '减少' : '增加'}「${target}」${lifecycle === 'next_feed' ? '（仅下一轮）' : '（长期）'}`),
      weight: num(action.weight, 0.7) * (direction === 'negative' ? -1 : 1),
      hardFilter: action.hard_filter === true || action.hardFilter === true,
    } as ParsedInstruction['actions'][number]
  }) : []
  return {
    parseId: str(raw.instruction_id ?? raw.parse_id ?? raw.parseId, `instruction-${Date.now()}`),
    originalText: str(raw.text ?? raw.original_text ?? raw.originalText),
    parseConfidence: num(raw.parse_confidence ?? raw.parseConfidence),
    requiresConfirmation: raw.needs_confirmation === true || raw.requires_confirmation === true || raw.requiresConfirmation === true,
    clarification: str(raw.clarification) || undefined,
    parser: str(raw.parser) || undefined,
    actions,
  }
}

function normalizePreferences(rawValue: unknown): PreferenceCollection {
  const raw = rec(rawValue)
  const items = Array.isArray(raw.items) ? raw.items : Array.isArray(raw.preferences) ? raw.preferences : []
  return {
    projectedAt: str(raw.projected_at ?? raw.projectedAt, new Date().toISOString()),
    items: items.map((value, index) => {
      const item = rec(value)
      const eventsRaw = Array.isArray(item.events) ? item.events : Array.isArray(item.timeline) ? item.timeline : []
      const direction = str(item.direction ?? item.polarity) === 'negative' || num(item.weight) < 0 ? 'negative' : 'positive'
      const confidence = num(item.confidence, 0.5)
      const rawStatus = str(item.status)
      const status = rawStatus === 'effective' || rawStatus === 'active'
        ? 'active'
        : rawStatus === 'weak'
          ? 'weak'
          : rawStatus === 'dormant' || rawStatus === 'sleeping'
            ? 'sleeping'
            : item.active === false || confidence < 0.55
              ? 'sleeping'
              : confidence < 0.75 ? 'weak' : 'active'
      const predicate = rec(item.predicate)
      const scopeValue = str(item.label ?? item.scope_value ?? predicate.scope_value ?? predicate.value, `偏好 ${index + 1}`)
      const scopeType = str(item.scope_type ?? predicate.scope_type ?? 'tag')
      const hardFilter = item.hard_filter === true || item.hard_filter === 1
      const active = item.active !== false && item.active !== 0
      return {
        id: str(item.id ?? item.preference_id, `preference-${index}`),
        label: scopeValue,
        direction,
        scopeType,
        scopeValue,
        hardFilter,
        active,
        lifecycle: str(item.lifecycle) === 'next_run' ? 'next_feed' : 'long_term',
        weight: Math.abs(num(item.weight, 0.7)) * (direction === 'negative' ? -1 : 1),
        alpha: num(item.alpha, 2),
        beta: num(item.beta, 2),
        confidence,
        evidenceCount: num(item.evidence_count ?? item.evidenceCount),
        status,
        source: str(item.source, '本地事件'),
        updatedAt: iso(item.updated_at ?? item.updatedAt),
        effect: str(item.effect) || undefined,
        events: eventsRaw.map((eventValue, eventIndex) => {
          const event = rec(eventValue)
          return {
            id: str(event.id ?? event.event_id, `event-${eventIndex}`),
            type: str(event.type ?? event.event_type, 'EVIDENCE_ADDED'),
            createdAt: iso(event.created_at ?? event.occurred_at),
            summary: str(event.summary ?? event.reason, '偏好状态发生变化'),
            alpha: typeof event.alpha === 'number' ? event.alpha : undefined,
            beta: typeof event.beta === 'number' ? event.beta : undefined,
            weight: typeof event.weight === 'number' ? event.weight : undefined,
          }
        }),
      } as PreferenceCollection['items'][number]
    }),
  }
}

function normalizeQuestion(rawValue: unknown): AnomalyQuestion | null {
  if (!rawValue) return null
  const wrapper = rec(rawValue)
  if (wrapper.question === null) return null
  const raw = rec(typeof wrapper.question === 'object' ? wrapper.question : wrapper)
  if (!raw.id) return null
  return {
    id: str(raw.id),
    text: str(raw.text ?? raw.question, '这次选择有什么特别之处？'),
    context: str(raw.context) || undefined,
    scope: str(raw.scope ?? raw.scope_key, 'general'),
    createdAt: iso(raw.created_at),
    options: Array.isArray(raw.options) ? raw.options.map((value, index) => {
      const option = typeof value === 'string' ? { label: value } : rec(value)
      return { id: str(option.id, String(index)), label: str(option.label ?? option.text, String(value)), detail: str(option.detail) || undefined }
    }) : [],
  }
}

function normalizeMetrics(rawValue: unknown): Metrics {
  const raw = rec(rawValue)
  const satisfaction = rec(raw.satisfaction)
  const engagement = rec(raw.engagement)
  const utility = rec(raw.utility)
  const satisfactionDaily = Array.isArray(satisfaction.daily) ? satisfaction.daily : []
  const engagementDaily = Array.isArray(engagement.daily) ? engagement.daily : []
  const utilityDaily = Array.isArray(utility.daily) ? utility.daily : []
  const dailyRaw = Array.isArray(raw.daily) ? raw.daily : Array.isArray(raw.series) ? raw.series : []
  const reasonsRaw = Array.isArray(raw.reasons) ? raw.reasons : []
  return {
    satisfaction: {
      worth: num(satisfaction.worth),
      rated: num(satisfaction.rated),
      worthRate: typeof (satisfaction.worth_rate ?? satisfaction.worthRate) === 'number' ? num(satisfaction.worth_rate ?? satisfaction.worthRate) : null,
      daily: satisfactionDaily.map((value) => { const day = rec(value); return { date: str(day.date), worth: num(day.worth), ratings: num(day.ratings), worthRate: typeof (day.worth_rate ?? day.worthRate) === 'number' ? num(day.worth_rate ?? day.worthRate) : null } }),
    },
    engagement: {
      averageWatchReward: typeof (engagement.average_watch_reward ?? engagement.averageWatchReward) === 'number' ? num(engagement.average_watch_reward ?? engagement.averageWatchReward) : null,
      outcomes: num(engagement.outcomes),
      seriousImpressions: num(engagement.serious_impressions ?? engagement.seriousImpressions),
      coverageRate: num(engagement.coverage_rate ?? engagement.coverageRate),
      daily: engagementDaily.map((value) => { const day = rec(value); return { date: str(day.date), outcomes: num(day.outcomes), averageWatchReward: typeof (day.average_watch_reward ?? day.averageWatchReward) === 'number' ? num(day.average_watch_reward ?? day.averageWatchReward) : null, coverageRate: num(day.coverage_rate ?? day.coverageRate) } }),
    },
    utility: {
      score: num(utility.score ?? raw.average_reward),
      seriousImpressions: num(utility.serious_impressions ?? utility.seriousImpressions ?? raw.effective_impressions),
      daily: utilityDaily.map((value) => { const day = rec(value); return { date: str(day.date), score: num(day.score), impressions: num(day.impressions) } }),
    },
    activeDays: num(raw.active_days ?? raw.activeDays),
    validImpressions: num(raw.valid_impressions ?? raw.validImpressions ?? raw.impressions),
    attributedWatches: num(raw.attributed_watches ?? raw.attributedWatches ?? raw.watches),
    averageReward: num(raw.average_reward ?? raw.averageReward ?? raw.reward),
    relativeLift: typeof (raw.relative_lift ?? raw.relativeLift) === 'number' ? num(raw.relative_lift ?? raw.relativeLift) : undefined,
    winProbability: typeof (raw.win_probability ?? raw.winProbability) === 'number' ? num(raw.win_probability ?? raw.winProbability) : undefined,
    bounceRate: typeof (raw.bounce_rate ?? raw.bounceRate) === 'number' ? num(raw.bounce_rate ?? raw.bounceRate) : undefined,
    coverageDelta: typeof (raw.coverage_delta ?? raw.coverageDelta) === 'number' ? num(raw.coverage_delta ?? raw.coverageDelta) : undefined,
    phase: str(raw.phase, 'shadow'),
    phaseLabel: str(raw.phase_label ?? raw.phaseLabel) || undefined,
    daily: dailyRaw.map((value) => { const day = rec(value); return { date: str(day.date), reward: num(day.reward), impressions: num(day.impressions), watches: num(day.watches) } }),
    reasons: reasonsRaw.map((value) => { const reason = rec(value); return { label: str(reason.label), value: num(reason.value) } }),
  }
}

function normalizeHealth(rawValue: unknown): SystemHealth {
  const raw = rec(rawValue)
  const provider = rec(raw.provider)
  const database = rec(raw.database)
  const cloud = rec(raw.cloud ?? raw.llm)
  const backup = rec(raw.backup)
  const deepseek = rec(cloud.deepseek)
  const kimi = rec(cloud.kimi)
  return {
    overall: str(raw.overall ?? raw.status, 'offline') === 'ok' ? 'healthy' : str(raw.overall ?? raw.status, 'offline'),
    version: str(raw.version) || undefined,
    provider: {
      state: str(provider.state ?? provider.status, 'offline'),
      label: str(provider.label) || undefined,
      reason: str(provider.reason) || undefined,
      pausedUntil: str(provider.paused_until ?? provider.pausedUntil) || undefined,
      riskCount7d: num(provider.risk_count_7d ?? provider.riskCount7d),
      source: str(provider.source) || undefined,
    },
    database: { state: str(database.state ?? database.status, 'unknown'), detail: str(database.detail) || undefined, lastBackupAt: str(database.last_backup_at ?? backup.last_backup_at) || undefined },
    llm: {
      cloudEnabled: cloud.enabled === true || cloud.cloud_enabled === true,
      deepseek: { state: str(deepseek.state ?? deepseek.status, cloud.enabled ? 'unknown' : 'disabled'), model: str(deepseek.model, 'deepseek-v4-flash') },
      kimi: { state: str(kimi.state ?? kimi.status, cloud.enabled ? 'unknown' : 'disabled'), model: str(kimi.model, 'kimi-k2.6') },
    },
    pendingAttribution: num(raw.pending_attribution ?? raw.pendingAttribution),
    backupPath: str(backup.path ?? raw.backup_path) || undefined,
  }
}

function isNetworkError(error: unknown): boolean {
  return error instanceof TypeError
}

async function withFixture<T>(real: () => Promise<T>, fallback: () => T): Promise<T> {
  if (fixtureMode()) return fallback()
  try {
    return await real()
  } catch (error) {
    if (isNetworkError(error)) {
      console.info('Cocoon API unavailable; using local fixture.', error)
      return fallback()
    }
    throw error
  }
}

async function writeOrFixture<T>(real: () => Promise<T>, fallback: () => T): Promise<T> {
  if (fixtureMode()) return fallback()
  return real()
}

export const api = {
  createFeedRun: (mode = 'auto') => withFixture(
    async () => normalizeFeed(await request<unknown>('/feed-runs', {
      method: 'POST',
      body: JSON.stringify({ mode: mode === 'interleave' ? 'interleaving' : mode === 'rerank' ? 'mine' : mode, limit: 12 }),
    }, 15_000)),
    () => fixtureFeed(mode),
  ),

  getRunCandidateDetails: (runId: string) => withFixture(
    async () => {
      const raw = rec(await request<unknown>(`/feed-runs/${encodeURIComponent(runId)}/candidates`))
      const items = Array.isArray(raw.candidates) ? raw.candidates : []
      return items.map(normalizeCandidate)
    },
    () => [] as FeedCandidate[],
  ),

  getCurrentInteractions: (bvids: string[]) => withFixture(
    async () => {
      const raw = rec(await request<unknown>('/interactions/current', {
        method: 'POST',
        body: JSON.stringify({ bvids }),
      }))
      const allowed = new Set<VerifiedInteractionType>(['LIKE', 'COIN', 'FAVORITE', 'COMMENT', 'FOLLOW', 'TRIPLE', 'VOTE'])
      const items = Array.isArray(raw.items) ? raw.items : []
      return Object.fromEntries(items.map((value) => {
        const item = rec(value)
        const active = Array.isArray(item.active)
          ? item.active.map((type) => String(type).toUpperCase() as VerifiedInteractionType).filter((type) => allowed.has(type))
          : []
        return [str(item.bvid), active]
      }).filter(([bvid]) => Boolean(bvid))) as Record<string, VerifiedInteractionType[]>
    },
    () => ({} as Record<string, VerifiedInteractionType[]>),
  ),

  parseInstruction: (text: string, defaultLifecycle: 'next_run' | 'persistent' = 'persistent') => writeOrFixture(
    async () => normalizeInstruction(await request<unknown>('/instructions/parse', { method: 'POST', body: JSON.stringify({ text, default_lifecycle: defaultLifecycle }) })),
    () => fixtureParse(text),
  ),

  confirmInstruction: (parseId: string, actions: ParsedInstruction['actions']) => writeOrFixture(
    () => request<{ ok: boolean; preference_ids?: string[] }>('/instructions/confirm', {
      method: 'POST', body: JSON.stringify({
        instruction_id: parseId,
        confirmed: true,
        actions: actions.map((action) => ({
          action_id: action.actionId,
          direction: action.direction,
          target: action.target,
          lifecycle: action.lifecycle,
          weight: action.weight,
          hard_filter: action.hardFilter,
        })),
      }),
    }),
    () => ({ ok: true, preference_ids: [`fixture-pref-${Date.now()}`] }),
  ),

  undoInstruction: (parseId: string) => writeOrFixture(
    () => request<{ ok: boolean }>('/instructions/undo', { method: 'POST', body: JSON.stringify({ instruction_id: parseId }) }),
    () => ({ ok: true }),
  ),

  getPreferences: () => withFixture(
    async () => normalizePreferences(await request<unknown>('/preferences')),
    () => fixturePreferences,
  ),

  togglePreference: (preferenceId: string) => writeOrFixture(
    () => request<{ ok: boolean; preference?: unknown }>(`/preferences/${encodeURIComponent(preferenceId)}/toggle`, { method: 'POST' }),
    () => ({ ok: true }),
  ),

  deletePreference: (preferenceId: string) => writeOrFixture(
    () => request<{ ok: boolean; deleted?: boolean }>(`/preferences/${encodeURIComponent(preferenceId)}/delete`, { method: 'POST' }),
    () => ({ ok: true }),
  ),

  updatePreference: (preferenceId: string, updates: { weight?: number; hard_filter?: boolean }) => writeOrFixture(
    () => request<{ ok: boolean; preference?: unknown }>(`/preferences/${encodeURIComponent(preferenceId)}/update`, {
      method: 'POST',
      body: JSON.stringify(updates),
    }),
    () => ({ ok: true }),
  ),

  createManualPreference: (input: ManualPreferenceInput) => writeOrFixture(
    () => request<{ ok: boolean; preference_id?: string }>('/preferences/manual', {
      method: 'POST',
      body: JSON.stringify(input),
    }),
    () => ({ ok: true, preference_id: `fixture-pref-${Date.now()}` }),
  ),

  rollbackPreview: (targetAt: string) => withFixture(
    async () => {
      const raw = rec(await request<unknown>('/preferences/rollback-preview', {
        method: 'POST', body: JSON.stringify({ target_at: new Date(targetAt).getTime() }),
      }))
      return {
        rollbackId: str(raw.preview_token ?? raw.rollback_id) || undefined,
      targetAt: iso(raw.target_at, targetAt),
        eventCount: num(raw.event_count, Array.isArray(raw.changes) ? raw.changes.length : 0),
        changes: Array.isArray(raw.changes) ? raw.changes.map((value, index) => { const change = rec(value); return { preferenceId: str(change.preference_id, String(index)), label: str(change.label, '偏好'), from: str(change.from ?? change.before, '当前状态'), to: str(change.to ?? change.after, '目标状态') } }) : [],
      }
    },
    () => fixtureRollbackPreview(targetAt),
  ),

  rollback: (preview: RollbackPreview) => writeOrFixture(
    () => request<{ ok: boolean; rollback_group?: string }>('/preferences/rollback', {
      method: 'POST', body: JSON.stringify({ target_at: new Date(preview.targetAt).getTime(), preview_token: preview.rollbackId }),
    }),
    () => ({ ok: true, rollback_group: `fixture-${Date.now()}` }),
  ),

  getQuestion: () => withFixture(
    async () => normalizeQuestion(await request<unknown>('/questions/next')),
    () => fixtureQuestion,
  ),

  answerQuestion: (questionId: string, optionId: string) => writeOrFixture(
    () => request<{ ok: boolean }>(`/questions/${encodeURIComponent(questionId)}/answer`, {
      method: 'POST', body: JSON.stringify({ answer: optionId, option_id: optionId }),
    }),
    () => ({ ok: true }),
  ),

  ignoreQuestion: (questionId: string) => writeOrFixture(
    () => request<{ ok: boolean }>(`/questions/${encodeURIComponent(questionId)}/ignore`, { method: 'POST' }),
    () => ({ ok: true }),
  ),

  getMetrics: () => withFixture(
    async () => normalizeMetrics(await request<unknown>('/metrics')),
    () => fixtureMetrics,
  ),

  getHealth: () => withFixture(
    async () => normalizeHealth(await request<unknown>('/system/health')),
    () => fixtureHealth,
  ),

  updateCloudSettings: (deepseekEnabled: boolean, kimiEnabled: boolean) => writeOrFixture(
    () => request<{ ok: boolean; deepseek_enabled: boolean; kimi_enabled: boolean }>('/system/cloud-settings', {
      method: 'POST',
      body: JSON.stringify({
        deepseek_enabled: deepseekEnabled,
        kimi_enabled: kimiEnabled,
      }),
    }),
    () => ({ ok: true, deepseek_enabled: deepseekEnabled, kimi_enabled: kimiEnabled }),
  ),

  probeProvider: () => writeOrFixture(
    () => request<{ ok: boolean; candidate_count: number }>('/system/provider/probe', {
      method: 'POST',
    }),
    () => ({ ok: true, candidate_count: 0 }),
  ),

  importCandidate: (input: string) => writeOrFixture(
    async () => {
      const candidate = /^BV[\w]+$/i.test(input.trim()) ? { bvid: input.trim() } : { url: input.trim() }
      const raw = rec(await request<unknown>('/candidates/manual', { method: 'POST', body: JSON.stringify({ items: [candidate] }) }))
      const imported = num(raw.imported)
      const bvids = Array.isArray(raw.bvids) ? raw.bvids.map(String) : []
      return { accepted: imported > 0, bvid: bvids[0], message: imported > 0 ? `已加入 ${imported} 条候选` : '没有导入任何候选' }
    },
    () => ({ accepted: /^BV[\w]+$/i.test(input.trim()) || /bilibili\.com\/video\//.test(input), bvid: input.match(/BV[\w]+/i)?.[0], message: '已加入下一次候选池' }),
  ),

  importCandidates: (input: string) => writeOrFixture(
    async () => {
      const raw = rec(await request<unknown>('/candidates/manual', { method: 'POST', body: JSON.stringify({ input }) }))
      const imported = num(raw.imported)
      return { imported, message: imported > 0 ? `已加入 ${imported} 条候选` : '没有导入任何候选' }
    },
    () => ({ imported: 0, message: '演示模式不支持导入' }),
  ),

  setPhaseOverride: (phase: string | null) => writeOrFixture(
    () => request<{ ok: boolean; phase_override: string | null; effective_phase: string }>('/system/phase-override', {
      method: 'POST',
      body: JSON.stringify({ phase }),
    }),
    () => ({ ok: true, phase_override: phase, effective_phase: phase || 'shadow' }),
  ),
}
