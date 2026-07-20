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
  FeedRun,
  ManualCandidateResult,
  Metrics,
  ParsedInstruction,
  PreferenceCollection,
  RollbackPreview,
  SystemHealth,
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

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 9_000)
  try {
    const response = await fetch(`${API}${path}`, {
      ...init,
      signal: controller.signal,
      headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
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

function normalizeCandidate(rawValue: unknown, index: number): FeedCandidate {
  const raw = rec(rawValue)
  const video = rec(raw.video)
  const owner = rec(video.owner ?? raw.owner)
  const ranker = rec(raw.ranker)
  const bvid = str(video.bvid ?? raw.bvid, `unknown-${index}`)
  const tagsRaw = video.tags ?? raw.tags
  const tags = Array.isArray(tagsRaw)
    ? tagsRaw.map((tag) => typeof tag === 'string' ? tag : str(rec(tag).name)).filter(Boolean)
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
    url: str(video.url ?? raw.url, `https://www.bilibili.com/video/${bvid}`),
    source: raw.exploration === true ? '探索位' : str(ranker.source ?? raw.ranker ?? video.source ?? raw.source, '首页候选'),
    reason: str(ranker.reason ?? raw.reason ?? raw.why, raw.exploration === true ? '来自基础分前 70% 的探索候选' : '来自本次候选集'),
    category: str(video.category ?? video.tname ?? raw.category ?? raw.tname) || undefined,
    tags,
    // The database keeps zero-based positions; the product UI is one-based.
    position: typeof raw.position === 'number' ? raw.position + 1 : index + 1,
    officialPosition: num(ranker.official_position ?? raw.official_position) || undefined,
    modelPosition: num(ranker.model_position ?? raw.model_position) || undefined,
    score: num(ranker.score ?? raw.score) || undefined,
  }
}

function normalizeFeed(rawValue: unknown): FeedRun {
  const raw = rec(rawValue)
  const items = Array.isArray(raw.candidates) ? raw.candidates : Array.isArray(raw.items) ? raw.items : []
  return {
    runId: str(raw.run_id ?? raw.runId, `run-${Date.now()}`),
    mode: str(raw.mode, 'shadow'),
    algorithmVersion: str(raw.algorithm_version ?? raw.algorithmVersion, 'unknown'),
    randomSeed: num(raw.seed ?? raw.random_seed ?? raw.randomSeed) || undefined,
    createdAt: iso(raw.created_at ?? raw.createdAt),
    candidates: items.map(normalizeCandidate),
    provider: (() => {
      const provider = rec(raw.provider_status ?? raw.provider)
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
      return {
        id: str(item.id ?? item.preference_id, `preference-${index}`),
        label: scopeValue,
        direction,
        lifecycle: str(item.lifecycle) === 'next_run' ? 'next_feed' : 'long_term',
        weight: Math.abs(num(item.weight)) * (direction === 'negative' ? -1 : 1),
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
  const dailyRaw = Array.isArray(raw.daily) ? raw.daily : Array.isArray(raw.series) ? raw.series : []
  const reasonsRaw = Array.isArray(raw.reasons) ? raw.reasons : []
  return {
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

async function withFixture<T>(real: () => Promise<T>, fallback: () => T): Promise<T> {
  if (fixtureMode()) return fallback()
  try {
    return await real()
  } catch (error) {
    console.info('Cocoon API unavailable; using local fixture.', error)
    return fallback()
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
    })),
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

  parseInstruction: (text: string, defaultLifecycle: 'next_run' | 'persistent' = 'persistent') => writeOrFixture(
    async () => normalizeInstruction(await request<unknown>('/instructions/parse', { method: 'POST', body: JSON.stringify({ text, default_lifecycle: defaultLifecycle }) })),
    () => fixtureParse(text),
  ),

  confirmInstruction: (parseId: string, _actions: unknown[]) => writeOrFixture(
    () => request<{ ok: boolean; preference_ids?: string[] }>('/instructions/confirm', {
      method: 'POST', body: JSON.stringify({ instruction_id: parseId, confirmed: true }),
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
}
