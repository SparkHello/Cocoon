type KnownOr<T extends string> = T | (string & {})

export type AppRoute = 'feed' | 'instructions' | 'preferences' | 'insights' | 'settings'
export type FeedMode = KnownOr<'shadow' | 'interleave' | 'rerank'>
export type VerifiedInteractionType = 'LIKE' | 'COMMENT' | 'FOLLOW' | 'COIN' | 'FAVORITE' | 'TRIPLE' | 'VOTE'

export interface FeedFilterStatus {
  state: KnownOr<'applied' | 'not_applied' | 'all_filtered' | 'shadow_observed_only'>
  removed: number
  remaining?: number
  activeCount?: number
  matched?: number
  reordered?: boolean
  policyAdjusted?: boolean
  displayed?: number
  backfilled?: number
  shortfall?: number
  persistentCount?: number
  nextRunCount?: number
  semanticState?: KnownOr<'available' | 'partial' | 'unavailable' | 'not_required'>
  reasons: string[]
}

export interface ProviderStatus {
  state: KnownOr<'healthy' | 'paused' | 'disabled' | 'cache'>
  label?: string
  reason?: string
  pausedUntil?: string
  riskCount7d?: number
  source?: string
}

export interface FeedCandidate {
  impressionId: string
  bvid: string
  cid?: string
  title: string
  upName: string
  upMid?: string
  duration: number
  coverUrl?: string
  url: string
  source: string
  reason: string
  category?: string
  tags: string[]
  position: number
  officialPosition?: number
  modelPosition?: number
  score?: number
  activeInteractions: VerifiedInteractionType[]
}

export interface FeedRun {
  runId: string
  mode: FeedMode
  algorithmVersion: string
  randomSeed?: number
  createdAt: string
  candidates: FeedCandidate[]
  provider: ProviderStatus
  filterStatus?: FeedFilterStatus
  fixture?: boolean
}

export interface InstructionAction {
  actionId: string
  direction: 'positive' | 'negative' | 'neutral'
  target: string
  lifecycle: 'next_feed' | 'long_term' | 'temporary'
  summary: string
  weight?: number
  hardFilter?: boolean
}

export interface ParsedInstruction {
  parseId: string
  originalText: string
  parseConfidence: number
  requiresConfirmation: boolean
  clarification?: string
  parser?: string
  actions: InstructionAction[]
}

export interface PreferenceEvent {
  id: string
  type: string
  createdAt: string
  summary: string
  alpha?: number
  beta?: number
  weight?: number
}

export interface Preference {
  id: string
  label: string
  direction: 'positive' | 'negative'
  lifecycle: KnownOr<'long_term' | 'temporary'>
  weight: number
  alpha: number
  beta: number
  confidence: number
  evidenceCount: number
  status: KnownOr<'active' | 'weak' | 'sleeping' | 'inactive'>
  source: string
  updatedAt: string
  effect?: string
  events: PreferenceEvent[]
}

export interface PreferenceCollection {
  items: Preference[]
  projectedAt: string
}

export interface RollbackPreview {
  rollbackId?: string
  targetAt: string
  changes: Array<{ preferenceId: string; label: string; from: string; to: string }>
  eventCount: number
}

export interface AnomalyQuestion {
  id: string
  text: string
  context?: string
  options: Array<{ id: string; label: string; detail?: string }>
  scope: string
  createdAt: string
}

export interface Metrics {
  activeDays: number
  validImpressions: number
  attributedWatches: number
  averageReward: number
  relativeLift?: number
  winProbability?: number
  bounceRate?: number
  coverageDelta?: number
  phase: KnownOr<'shadow' | 'interleave' | 'rerank'>
  phaseLabel?: string
  daily: Array<{ date: string; reward: number; impressions: number; watches: number }>
  reasons: Array<{ label: string; value: number }>
}

export interface SystemHealth {
  overall: KnownOr<'healthy' | 'degraded' | 'offline'>
  version?: string
  provider: ProviderStatus
  database?: { state: string; detail?: string; lastBackupAt?: string }
  llm?: {
    cloudEnabled: boolean
    deepseek: { state: string; model: string }
    kimi: { state: string; model: string }
  }
  pendingAttribution?: number
  backupPath?: string
  fixture?: boolean
}

export interface ClientEvent {
  event_id: string
  impression_id: string
  event_type: string
  client_ts: string
  metadata: Record<string, unknown>
}

export interface ManualCandidateResult {
  accepted: boolean
  bvid?: string
  title?: string
  message: string
}
