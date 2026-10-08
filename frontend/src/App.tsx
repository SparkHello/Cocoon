import { useCallback, useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import {
  BadgeCheck,
  BarChart3,
  Bookmark,
  Check,
  ChevronDown,
  ChevronRight,
  CircleAlert,
  Coins,
  ExternalLink,
  Eye,
  EyeOff,
  Heart,
  History,
  Home,
  Import,
  Info,
  Lightbulb,
  LoaderCircle,
  MessageCircle,
  MessageCircleQuestion,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  Send,
  Settings,
  ShieldCheck,
  SlidersHorizontal,
  ThumbsDown,
  ThumbsUp,
  Trash2,
  TrendingUp,
  Undo2,
  UserPlus,
  UserRound,
  Vote,
  WifiOff,
  X,
  Zap,
} from 'lucide-react'
import { api, fixtureMode, setFixtureMode } from './api'
import { enqueueEvent, flushEvents, overlayPendingInteractions } from './eventQueue'
import { armWatchEstimate, disarmWatchEstimate } from './watchEstimate'
import { claimSatisfactionPrompt } from './satisfactionPrompt'
import {
  buildWatchCorrection,
  correctionWatchSeconds,
  nextPolicyDirection,
  type CorrectionChoice,
} from './feedbackLogic'
import type {
  AnomalyQuestion,
  AppRoute,
  FeedCandidate,
  FeedFilterStatus,
  FeedRun,
  ManualPreferenceInput,
  Metrics,
  ParsedInstruction,
  Preference,
  PreferenceCollection,
  RollbackPreview,
  SystemHealth,
  VerifiedInteractionType,
} from './types'

const routes: Array<{ id: AppRoute; label: string; short: string; icon: typeof Home }> = [
  { id: 'feed', label: '推荐流', short: '推荐', icon: Home },
  { id: 'preferences', label: '偏好与规则', short: '规则', icon: SlidersHorizontal },
  { id: 'insights', label: '推荐洞察', short: '洞察', icon: BarChart3 },
  { id: 'settings', label: '系统设置', short: '设置', icon: Settings },
]

const titles: Record<AppRoute, { title: string; eyebrow: string }> = {
  feed: { title: '为你重新发现', eyebrow: '个性化推荐流' },
  preferences: { title: '清晰掌控偏好与过滤规则', eyebrow: '偏好与规则中心' },
  insights: { title: '算法成长与推荐价值透明看板', eyebrow: '推荐效果与洞察' },
  settings: { title: '本地服务与边界设置', eyebrow: '系统与安全边界' },
}

const cn = (...parts: Array<string | false | null | undefined>) => parts.filter(Boolean).join(' ')
const formatDuration = (seconds: number) => {
  if (!seconds) return '--:--'
  const h = Math.floor(seconds / 3600)
  const m = Math.floor((seconds % 3600) / 60)
  const s = Math.floor(seconds % 60)
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}` : `${m}:${String(s).padStart(2, '0')}`
}
const formatTime = (iso?: string) => {
  if (!iso) return '尚无记录'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return new Intl.DateTimeFormat('zh-CN', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(date)
}
const pct = (value = 0, digits = 0) => `${(value * 100).toFixed(digits)}%`
const humanError = (error: unknown) => error instanceof Error ? error.message : '操作没有完成，请稍后重试'

const interactionOptions: Array<{
  type: VerifiedInteractionType
  label: string
  detail: string
  icon: typeof Heart
}> = [
  { type: 'LIKE', label: '点赞', detail: '已在 B 站点赞', icon: ThumbsUp },
  { type: 'COIN', label: '投币', detail: '已在 B 站投币', icon: Coins },
  { type: 'FAVORITE', label: '收藏', detail: '已收藏这条', icon: Bookmark },
  { type: 'TRIPLE', label: '三连', detail: '点赞、投币与收藏', icon: Zap },
  { type: 'COMMENT', label: '评论', detail: '只记是否发生', icon: MessageCircle },
  { type: 'FOLLOW', label: '关注', detail: '已关注该 UP', icon: UserPlus },
  { type: 'VOTE', label: '投票', detail: '已参与相关投票', icon: Vote },
]

const interactionLabel = (type: VerifiedInteractionType) => interactionOptions.find((option) => option.type === type)?.label || type

function routeFromHash(): AppRoute {
  const value = window.location.hash.replace(/^#\/?/, '') as AppRoute
  return routes.some((route) => route.id === value) ? value : 'feed'
}

export function App() {
  const [route, setRoute] = useState<AppRoute>(routeFromHash)
  const [toast, setToast] = useState<{ text: string; tone: 'success' | 'error' | 'info' } | null>(null)
  const [health, setHealth] = useState<SystemHealth | null>(null)

  useEffect(() => {
    const onHash = () => setRoute(routeFromHash())
    const onSyncError = () => setToast({ text: '反馈暂未同步，已安全保存在本机等待重试', tone: 'error' })
    window.addEventListener('hashchange', onHash)
    window.addEventListener('cocoon:event-sync-error', onSyncError)
    void api.getHealth().then(setHealth)
    return () => {
      window.removeEventListener('hashchange', onHash)
      window.removeEventListener('cocoon:event-sync-error', onSyncError)
    }
  }, [])

  useEffect(() => {
    if (!toast) return
    const timer = window.setTimeout(() => setToast(null), 3_600)
    return () => window.clearTimeout(timer)
  }, [toast])

  const notify = useCallback((text: string, tone: 'success' | 'error' | 'info' = 'success') => setToast({ text, tone }), [])
  const navigate = (next: AppRoute) => {
    window.location.hash = next
    setRoute(next)
    window.scrollTo({ top: 0, behavior: 'smooth' })
  }

  return (
    <div className="app-shell">
      <aside className="side-nav">
        <Logo />
        <nav aria-label="主导航">
          {routes.map((item) => <NavButton key={item.id} item={item} active={route === item.id} onClick={() => navigate(item.id)} />)}
        </nav>
        <div className="side-status">
          <div className={cn('status-dot', health?.overall === 'healthy' && 'healthy')} />
          <div>
            <span>本地服务</span>
            <strong>{health?.fixture ? '演示模式' : health?.overall === 'healthy' ? '运行正常' : '等待连接'}</strong>
          </div>
        </div>
      </aside>

      <main className="main-content">
        <PageHeader route={route} health={health} />
        <div style={{ display: route === 'feed' ? 'block' : 'none' }}>
          <FeedPage notify={notify} />
        </div>
        <div style={{ display: route === 'preferences' ? 'block' : 'none' }}>
          <PreferencesPage notify={notify} />
        </div>
        <div style={{ display: route === 'insights' ? 'block' : 'none' }}>
          <InsightsPage active={route === 'insights'} notify={notify} />
        </div>
        <div style={{ display: route === 'settings' ? 'block' : 'none' }}>
          <SettingsPage health={health} setHealth={setHealth} notify={notify} />
        </div>
      </main>

      <nav className="bottom-nav" aria-label="移动端主导航">
        {routes.map((item) => <NavButton key={item.id} item={item} active={route === item.id} onClick={() => navigate(item.id)} compact />)}
      </nav>

      {toast && (
        <div className={cn('toast', `toast-${toast.tone}`)} role="status">
          {toast.tone === 'success' ? <Check size={18} /> : toast.tone === 'error' ? <CircleAlert size={18} /> : <Info size={18} />}
          <span>{toast.text}</span>
        </div>
      )}
    </div>
  )
}

export default App

function Logo() {
  return (
    <div className="logo" aria-label="Cocoon">
      <div className="logo-mark"><Eye size={22} strokeWidth={2.4} /></div>
      <div><strong>Cocoon</strong><span>推荐实验室</span></div>
    </div>
  )
}

function NavButton({ item, active, onClick, compact = false }: {
  item: typeof routes[number]
  active: boolean
  onClick: () => void
  compact?: boolean
}) {
  const Icon = item.icon
  return (
    <button className={cn('nav-button', active && 'active', compact && 'compact')} onClick={onClick} aria-current={active ? 'page' : undefined}>
      <Icon size={compact ? 20 : 19} strokeWidth={active ? 2.5 : 2} />
      <span>{compact ? item.short : item.label}</span>
    </button>
  )
}

function PageHeader({ route, health }: { route: AppRoute; health: SystemHealth | null }) {
  const providerState = health?.provider?.state
  return (
    <header className="page-header">
      <div>
        <span className="eyebrow">{titles[route].eyebrow}</span>
        <h1>{titles[route].title}</h1>
      </div>
      <div className={cn('health-pill', providerState === 'paused' && 'warning', providerState === 'disabled' && 'danger')}>
        <span className="health-pulse" />
        {health?.fixture ? '演示数据' : providerState === 'paused' ? '采集已暂停' : providerState === 'disabled' ? '仅本地候选' : '本地安全运行'}
      </div>
    </header>
  )
}

function FeedPage({ notify }: { notify: (text: string, tone?: 'success' | 'error' | 'info') => void }) {
  const [run, setRun] = useState<FeedRun | null>(null)
  const [loading, setLoading] = useState(true)
  const [mode, setMode] = useState('auto')
  const [question, setQuestion] = useState<AnomalyQuestion | null>(null)
  const [page, setPage] = useState(1)
  const [showImport, setShowImport] = useState(false)
  const [importText, setImportText] = useState('')
  const pendingTimers = useRef<number[]>([])

  const load = useCallback(async (append = false) => {
    pendingTimers.current.forEach(clearTimeout)
    pendingTimers.current = []
    setLoading(true)
    try {
      const next = await api.createFeedRun(mode)
      const activeByBvid = next.fixture
        ? Object.fromEntries(next.candidates.map((candidate) => [candidate.bvid, candidate.activeInteractions]))
        : await api.getCurrentInteractions(next.candidates.map((candidate) => candidate.bvid))
      next.candidates = next.candidates.map((candidate) => ({
        ...candidate,
        activeInteractions: overlayPendingInteractions(
          candidate.bvid,
          activeByBvid[candidate.bvid] || [],
        ),
      }))
      setRun((current) => append && current ? {
        ...next,
        candidates: [
          ...current.candidates,
          ...next.candidates.map((candidate, index) => ({
            ...candidate,
            position: current.candidates.length + index + 1,
          })),
        ],
      } : next)
      if (append) setPage((value) => value + 1)
      else setPage(1)
      for (const delay of [2_500, 14_000]) {
        pendingTimers.current.push(window.setTimeout(() => {
          void api.getRunCandidateDetails(next.runId).then((details) => {
            if (!details.length) return
            const byId = new Map(details.map((candidate) => [candidate.impressionId, candidate]))
            setRun((current) => current ? {
              ...current,
              candidates: current.candidates.map((candidate) => {
                const detail = byId.get(candidate.impressionId)
                return detail ? {
                  ...detail,
                  position: candidate.position,
                  activeInteractions: candidate.activeInteractions,
                } : candidate
              }),
            } : current)
          }).catch(() => undefined)
        }, delay))
      }
    } catch (error) {
      notify(humanError(error), 'error')
    } finally {
      setLoading(false)
    }
  }, [mode, notify])

  useEffect(() => {
    void load(false)
    return () => { pendingTimers.current.forEach(clearTimeout) }
  }, [mode]) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { void api.getQuestion().then(setQuestion).catch(() => undefined) }, [])

  return (
    <div className="page-stack">
      <InstructionComposer compact onApplied={() => void load(false)} notify={notify} />

      {run?.provider?.state === 'paused' || run?.provider?.state === 'disabled' || run?.provider?.state === 'probe_required' ? (
        <CircuitBanner provider={run.provider} />
      ) : run?.fixture ? (
        <div className="soft-banner"><Info size={18} /><span>后端暂未连接，当前用演示候选展示完整体验。写操作不会伪装成已保存。</span></div>
      ) : null}

      {run && <FeedFilterSummary status={run.filterStatus} mode={run.mode} candidateCount={run.candidates.length} />}

      {question && <QuestionCard question={question} onDone={() => setQuestion(null)} notify={notify} />}

      <section className="feed-toolbar" aria-label="推荐流控制">
        <div>
          <h2>这一轮，为你推荐这些内容</h2>
          <p>{run ? `当前展示 ${run.candidates.length} 条候选 · ${run.algorithmVersion}` : '正在准备候选'}</p>
        </div>
        <div className="toolbar-actions">
          <div className="segmented" aria-label="排序模式">
            {([['auto', '自动'], ['shadow', '原序'], ['interleave', '对比'], ['rerank', '重排']] as const).map(([value, label]) => (
              <button
                key={value}
                className={cn(mode === value && 'active')}
                onClick={() => { setMode(value); void load(false) }}
                disabled={loading}
                title={value === 'auto' ? '自动根据阶段智能排序' : value === 'shadow' ? '保留 B 站原序（仅排除过滤项）' : value === 'interleave' ? '算法与原序对比实验' : '全量智能偏好重排'}
              >
                {label}
              </button>
            ))}
          </div>
          <button className="icon-button" onClick={() => setShowImport((value) => !value)} title="批量导入候选"><Import size={18} /></button>
          <button className="icon-button" onClick={() => void load(false)} title="换一批" disabled={loading}>
            <RefreshCw size={18} className={loading ? 'spin' : ''} />
          </button>
        </div>
      </section>

      {showImport && (
        <div className="soft-banner" style={{ flexDirection: 'column', alignItems: 'stretch', gap: '0.6rem' }}>
          <textarea
            value={importText}
            onChange={(event) => setImportText(event.target.value)}
            placeholder={'粘贴 BVID 或视频链接，每行一条\nBV1xx411c7mD\nhttps://www.bilibili.com/video/BV...'}
            rows={3}
            style={{ width: '100%', resize: 'vertical', borderRadius: '0.6rem', padding: '0.6rem', border: '1px solid var(--line-strong)', background: 'var(--surface)', color: 'inherit', fontFamily: 'inherit', fontSize: '13px' }}
          />
          <div style={{ display: 'flex', gap: '0.5rem', justifyContent: 'flex-end' }}>
            <button className="ghost-button" onClick={() => { setShowImport(false); setImportText('') }}>取消</button>
            <button className="primary-small" disabled={!importText.trim()} onClick={() => {
              void api.importCandidates(importText.trim()).then((result) => {
                notify(result.message, result.imported > 0 ? 'success' : 'info')
                if (result.imported > 0) { setImportText(''); setShowImport(false); void load(false) }
              }).catch((error) => notify(humanError(error), 'error'))
            }}>导入候选池</button>
          </div>
        </div>
      )}

      {loading && !run ? <VideoGridSkeleton /> : run?.candidates.length ? (
        <div className="video-grid">
          {run.candidates.map((candidate) => <VideoCard key={candidate.impressionId} candidate={candidate} runId={run.runId} fixture={run.fixture === true} notify={notify} />)}
        </div>
      ) : (
        <EmptyState icon={<WifiOff />} title="还没有候选" detail="可以在设置里手动粘贴一个视频链接，或稍后再刷新。" />
      )}

      {run && run.candidates.length > 0 && (
        <button className="load-more" onClick={() => void load(true)} disabled={loading}>
          {loading ? <LoaderCircle className="spin" size={18} /> : <Plus size={18} />}
          {loading ? '正在补充候选...' : `查看更多推荐（第 ${page + 1} 批）`}
        </button>
      )}
    </div>
  )
}

function CircuitBanner({ provider }: { provider: FeedRun['provider'] }) {
  return (
    <div className="circuit-banner">
      <div className="circuit-icon"><ShieldCheck size={22} /></div>
      <div>
        <strong>{provider.state === 'disabled' ? '采集适配器已停用' : provider.state === 'probe_required' ? '需要一次人工契约探测' : '采集适配器正在冷静一下'}</strong>
        <p>{provider.state === 'probe_required' ? '真实读取尚未放行；请在设置页主动探测，当前继续使用本地候选。' : provider.reason || '检测到风险响应，已按安全规则停止请求。当前只展示缓存与手动候选。'}{provider.pausedUntil ? ` 预计 ${formatTime(provider.pausedUntil)} 后可人工探测。` : ''}</p>
      </div>
      <span>{provider.riskCount7d ?? 0}/3 次</span>
    </div>
  )
}

function FeedFilterSummary({ status, candidateCount }: { status?: FeedFilterStatus; mode: string; candidateCount: number }) {
  const state = status?.state || 'not_applied'
  const applied = state === 'applied'
  const observing = state === 'shadow_observed_only'
  const allFiltered = state === 'all_filtered'
  const hardCount = status?.semantic?.hard_rule_count ?? 0
  const semanticDegraded = (status?.semanticState === 'unavailable' || status?.semanticState === 'partial') && (hardCount > 0 || allFiltered)
  const changed = status?.policyAdjusted ?? applied
  const title = semanticDegraded
    ? allFiltered ? '语义硬筛选暂未完成，候选未被放行' : '部分语义规则暂未完成'
    : applied
    ? changed ? '首页内容已参与筛选' : '首页规则已检查，本轮无需调整'
    : observing
      ? '首页筛选尚在观察'
      : allFiltered
        ? '本轮候选被规则全部拦下'
        : '首页筛选已开启'
  const detail = semanticDegraded
    ? `${status?.semanticState === 'unavailable' ? '语义分类当前不可用' : '语义分类只完成了一部分'}；可确定的标签、UP、分区和时长规则仍已执行${allFiltered ? '，未完成硬排除判断的候选按安全策略暂不展示' : ''}。`
    : applied
    ? changed
      ? `移除 ${status?.removed ?? 0} 条，${status?.matched ?? 0} 次命中明确偏好${status?.reordered ? '，并已调整顺序' : ''}；最终展示 ${status?.displayed ?? status?.remaining ?? candidateCount} 条${status?.backfilled ? `，从后续候选补足 ${status.backfilled} 条` : ''}。`
      : `${status?.activeCount ?? 0} 条明确规则已检查本轮首页候选，没有内容命中，顺序保持不变。`
    : observing
      ? `本轮识别到 ${status?.removed ?? 0} 条可过滤候选，但当前阶段没有改变原首页顺序。`
      : allFiltered
        ? `为避免用一条过强的规则让首页变空，请在偏好治理中调整或撤销硬筛选${status?.shortfall ? `；当前少 ${status.shortfall} 条` : ''}。`
        : '当前没有达到高置信阈值的硬筛选规则，软偏好仍会参与排序。'
  return (
    <section className={cn('filter-summary', applied && !semanticDegraded && 'applied', observing && 'observing', allFiltered && 'blocked', semanticDegraded && 'degraded')} aria-label="首页筛选状态">
      <span className="filter-summary-icon">{semanticDegraded || allFiltered ? <CircleAlert size={20} /> : applied ? <BadgeCheck size={20} /> : <SlidersHorizontal size={20} />}</span>
      <div className="filter-summary-copy">
        <div><strong>{title}</strong>{status?.activeCount !== undefined && <span>{status.activeCount} 条生效规则</span>}</div>
        <p>{detail}</p>
        {!!status?.reasons.length && <div className="filter-reasons">{status.reasons.slice(0, 3).map((reason) => <span key={reason}>{reason}</span>)}</div>}
      </div>
    </section>
  )
}

function VideoGridSkeleton() {
  return <div className="video-grid">{Array.from({ length: 8 }).map((_, i) => <div className="video-card skeleton-card" key={i}><div className="skeleton thumb" /><div className="skeleton line wide" /><div className="skeleton line" /></div>)}</div>
}

function useImpression(impressionId: string, runId: string, enabled = true) {
  const ref = useRef<HTMLElement | null>(null)
  const visible = useRef(false)
  const startedAt = useRef<number | null>(null)
  const accumulated = useRef(0)
  const sentValid = useRef(false)
  const sentSerious = useRef(false)

  useEffect(() => {
    if (!enabled) return
    const element = ref.current
    if (!element) return
    const pause = () => {
      if (startedAt.current !== null) {
        accumulated.current += performance.now() - startedAt.current
        startedAt.current = null
      }
    }
    const resume = () => {
      if (visible.current && document.visibilityState === 'visible') {
        startedAt.current = performance.now()
      }
    }
    const checkThresh = () => {
      const current = accumulated.current + (startedAt.current ? performance.now() - startedAt.current : 0)
      if (current >= 1_000 && !sentValid.current) {
        sentValid.current = true
        enqueueEvent(impressionId, 'IMPRESSION', { run_id: runId })
      }
      if (current >= 3_000 && !sentSerious.current) {
        sentSerious.current = true
        enqueueEvent(impressionId, 'SERIOUS_IMPRESSION', { run_id: runId })
      }
    }

    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting) {
          visible.current = true
          resume()
        } else {
          pause()
          visible.current = false
        }
      }
      checkThresh()
    }, { threshold: 0.5 })

    observer.observe(element)
    const timer = window.setInterval(checkThresh, 350)
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') pause()
      else resume()
      checkThresh()
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      pause()
      observer.disconnect()
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisibility)
      void flushEvents()
    }
  }, [impressionId, runId, enabled])

  return ref
}

function VideoCard({ candidate, runId, fixture = false, notify }: {
  candidate: FeedCandidate
  runId: string
  fixture?: boolean
  notify: (text: string, tone?: 'success' | 'error' | 'info') => void
}) {
  const cardRef = useImpression(candidate.impressionId, runId, !fixture)
  const [imageFailed, setImageFailed] = useState(false)
  const [recorderOpen, setRecorderOpen] = useState(false)
  const [activeInteractions, setActiveInteractions] = useState<VerifiedInteractionType[]>(candidate.activeInteractions || [])
  const [policyFeedback, setPolicyFeedback] = useState<'more' | 'less' | 'block' | null>(null)
  const [watchPrompt, setWatchPrompt] = useState<{
    watchSeconds: number
    duration: number
    observationId?: string
    ambiguous: boolean
    askSatisfaction: boolean
    correctionDone: boolean
  } | null>(null)
  const fallbackTone = Math.abs(candidate.bvid.split('').reduce((sum, ch) => sum + ch.charCodeAt(0), 0) % 6) + 1

  useEffect(() => {
    setActiveInteractions(candidate.activeInteractions || [])
  }, [candidate.activeInteractions])

  useEffect(() => {
    const onEstimated = (raw: Event) => {
      const detail = (raw as CustomEvent<{
        impressionId: string
        watchSeconds: number
        duration: number
        watchObservationId?: string
        ambiguous?: boolean
      }>).detail
      if (!detail || detail.impressionId !== candidate.impressionId) return
      const ambiguous = detail.ambiguous === true
      setWatchPrompt({
        watchSeconds: detail.watchSeconds,
        duration: detail.duration || candidate.duration,
        observationId: detail.watchObservationId,
        ambiguous,
        askSatisfaction: claimSatisfactionPrompt({
          impressionId: candidate.impressionId,
          ambiguous,
        }),
        correctionDone: false,
      })
    }
    window.addEventListener('cocoon:watch-estimated', onEstimated)
    return () => window.removeEventListener('cocoon:watch-estimated', onEstimated)
  }, [candidate.duration, candidate.impressionId])

  const openVideo = () => {
    enqueueEvent(candidate.impressionId, 'CLICK', { run_id: runId, url: candidate.url })
    void flushEvents()
    armWatchEstimate({
      impressionId: candidate.impressionId,
      bvid: candidate.bvid,
      runId,
      position: candidate.position,
      duration: candidate.duration,
    })
  }

  const handlePolicy = (direction: 'more' | 'less' | 'block' | 'clear') => {
    const effective = nextPolicyDirection(policyFeedback, direction)
    enqueueEvent(candidate.impressionId, 'POLICY_FEEDBACK', { direction: effective, run_id: runId })
    setPolicyFeedback(effective === 'clear' ? null : effective)
    notify(
      effective === 'clear'
        ? '已撤销这条推荐策略'
        : effective === 'more'
          ? '以后会适度多推类似内容'
          : effective === 'less'
            ? '以后会减少类似内容'
            : '已屏蔽这张卡片，可立即撤销',
      effective === 'block' ? 'info' : 'success',
    )
  }

  const handleWatchCorrection = (fraction: CorrectionChoice) => {
    if (!watchPrompt) return
    disarmWatchEstimate(candidate.impressionId)
    const correction = buildWatchCorrection({
      observationId: watchPrompt.observationId,
      duration: watchPrompt.duration,
      estimatedSeconds: watchPrompt.watchSeconds,
      choice: fraction,
      runId,
    })
    if (correction) enqueueEvent(candidate.impressionId, 'WATCH', correction)
    if (watchPrompt.askSatisfaction) {
      const correctedSeconds = correctionWatchSeconds(
        watchPrompt.duration,
        fraction,
        watchPrompt.watchSeconds,
      )
      setWatchPrompt({ ...watchPrompt, watchSeconds: correctedSeconds, correctionDone: true })
    } else {
      setWatchPrompt(null)
    }
    notify(fraction === 'accurate' ? '已确认估算准确' : '已用你的校正替换自动估算')
  }

  const handleSatisfaction = (rating: 'worth' | 'neutral' | 'not_worth') => {
    if (!watchPrompt) return
    enqueueEvent(candidate.impressionId, 'SATISFACTION', {
      rating,
      prompt_source: watchPrompt.ambiguous ? 'ambiguous_auto_estimate' : 'stable_20_percent',
      watch_observation_id: watchPrompt.observationId,
      run_id: runId,
    })
    setWatchPrompt(null)
    notify(rating === 'worth' ? '已记录：值得看' : rating === 'neutral' ? '已记录：一般' : '已记录：不值')
  }

  if (policyFeedback === 'block') {
    return (
      <article className="video-card blocked-card" ref={cardRef as React.RefObject<HTMLElement>}>
        <div>
          <EyeOff size={20} />
          <strong>这张卡片已屏蔽</strong>
          <span>它只会影响未来推荐策略，不会被算作满意度评价。</span>
          <button onClick={() => handlePolicy('clear')}><Undo2 size={14} />撤销屏蔽</button>
        </div>
      </article>
    )
  }

  return (
    <article className="video-card" ref={cardRef as React.RefObject<HTMLElement>}>
      <a href={candidate.url} target="_blank" rel="noopener noreferrer" className="video-thumb" onClick={openVideo}>
        {!imageFailed && candidate.coverUrl ? (
          <img src={candidate.coverUrl} alt={candidate.title} onError={() => setImageFailed(true)} loading="lazy" />
        ) : (
          <div className={cn('thumb-fallback', `thumb-tone-${fallbackTone}`)}>
            <Play size={26} fill="currentColor" />
            <span>{candidate.category || '视频内容'}</span>
          </div>
        )}
        <span className="duration">{formatDuration(candidate.duration)}</span>
        <span className="open-chip"><ExternalLink size={12} />在 B 站打开</span>
      </a>

      <div className="video-body">
        <div className="source-row">
          <span className={cn('source-chip', candidate.source === '探索位' && 'explore', candidate.source === 'Cocoon 重排' && 'filtered')}>
            {candidate.source}
          </span>
          <span className="position">#{candidate.position}</span>
        </div>

        <a href={candidate.url} target="_blank" rel="noopener noreferrer" className="video-title" title={candidate.title} onClick={openVideo}>
          {candidate.title}
        </a>

        <div className="up-row">
          <UserRound size={13} />
          <span>{candidate.upName}</span>
          {candidate.category && <><span className="dot-separator">·</span><span>{candidate.category}</span></>}
        </div>

        <div className="reason">
          <Lightbulb size={14} />
          <span>{candidate.reason}</span>
        </div>

        <div className="card-actions">
          <button
            className={cn(policyFeedback === 'more' && 'selected')}
            onClick={() => handlePolicy('more')}
            title="多推荐这类视频"
          >
            <Heart size={14} fill={policyFeedback === 'more' ? 'currentColor' : 'none'} />
            <span>多推</span>
          </button>
          <button
            className={cn(policyFeedback === 'less' && 'selected')}
            onClick={() => handlePolicy('less')}
            title="减少此类视频推荐"
          >
            <EyeOff size={14} />
            <span>少推</span>
          </button>
          <button
            onClick={() => handlePolicy('block')}
            title="不感兴趣 / 屏蔽"
          >
            <ThumbsDown size={14} />
            <span>屏蔽</span>
          </button>
          <button
            className={cn(activeInteractions.length > 0 && 'verified')}
            onClick={() => setRecorderOpen((value) => !value)}
            title="登记在 B 站的真实互动（点赞、投币、收藏等）"
          >
            <Bookmark size={14} />
            <span>{activeInteractions.length ? `${activeInteractions.length} 项互动` : '已互动'}</span>
          </button>
        </div>

        {activeInteractions.length > 0 && !recorderOpen && (
          <button className="confirmed-interactions" onClick={() => setRecorderOpen(true)}>
            <BadgeCheck size={14} />
            <span>已确认：{activeInteractions.map(interactionLabel).join('、')}</span>
            <em>修改</em>
          </button>
        )}

        {watchPrompt && (
          <div className="watch-correction" aria-label="校正观看估算">
            <div className="watch-correction-title">
              <div><strong>已估算观看 {Math.max(1, Math.round(watchPrompt.watchSeconds / 60))} 分钟</strong><span>估得不准可以立即校正</span></div>
              <button className="close-button" onClick={() => setWatchPrompt(null)} aria-label="关闭提示"><X size={15} /></button>
            </div>
            {!watchPrompt.correctionDone && (
              <div className="watch-correction-options" role="group" aria-label="观看进度校正">
                <button onClick={() => handleWatchCorrection(1)}>看完了</button>
                <button onClick={() => handleWatchCorrection(0.5)}>约一半</button>
                <button onClick={() => handleWatchCorrection(0.05)}>几乎没看</button>
                <button onClick={() => handleWatchCorrection('accurate')}>估算准确</button>
              </div>
            )}
            {watchPrompt.askSatisfaction && (
              <div className="satisfaction-question">
                <span>总体来说，这条视频值得看吗？</span>
                <div>
                  <button onClick={() => handleSatisfaction('worth')}><ThumbsUp size={13} />值得看</button>
                  <button onClick={() => handleSatisfaction('neutral')}>一般</button>
                  <button onClick={() => handleSatisfaction('not_worth')}><ThumbsDown size={13} />不值</button>
                </div>
              </div>
            )}
          </div>
        )}

        {recorderOpen && (
          <InteractionRecorder
            candidate={candidate}
            runId={runId}
            active={activeInteractions}
            onClose={() => setRecorderOpen(false)}
            onSaved={(updated) => {
              setActiveInteractions(updated)
              setRecorderOpen(false)
              notify('互动事实已更新，将用于校准偏好模型')
            }}
          />
        )}
      </div>
    </article>
  )
}

function InteractionRecorder({ candidate, runId, active, onClose, onSaved }: {
  candidate: FeedCandidate
  runId: string
  active: VerifiedInteractionType[]
  onClose: () => void
  onSaved: (next: VerifiedInteractionType[]) => void
}) {
  const [selected, setSelected] = useState<Set<VerifiedInteractionType>>(() => new Set(active))
  const [busy, setBusy] = useState(false)

  const toggle = (type: VerifiedInteractionType) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(type)) next.delete(type)
      else next.add(type)
      return next
    })
  }

  const save = async () => {
    setBusy(true)
    try {
      const list = Array.from(selected)
      const changed = new Set<VerifiedInteractionType>([...active, ...list])
      for (const item of changed) {
        const wasActive = active.includes(item)
        const isActive = selected.has(item)
        if (wasActive === isActive) continue
        const target = item === 'FOLLOW'
          ? `up:${candidate.upMid || candidate.upName}`
          : `video:${candidate.bvid}`
        enqueueEvent(candidate.impressionId, item, {
          run_id: runId,
          bvid: candidate.bvid,
          source: 'bilibili',
          target,
          delta: isActive ? 1 : -1,
          verified: true,
          verification: 'user_confirmed',
          dedupe_key: `bilibili:${target}:${item.toLowerCase()}`,
        })
      }
      await flushEvents()
      onSaved(list)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="interaction-recorder">
      <div className="interaction-heading">
        <div>
          <strong>登记真实互动事实</strong>
          <span>仅记录你确认的行为，不会替你在 B 站发请求</span>
        </div>
        <button className="close-button" onClick={onClose}><X size={15} /></button>
      </div>

      <div className="interaction-options">
        {interactionOptions.map(({ type, label, icon: Icon }) => {
          const isSelected = selected.has(type)
          return (
            <button
              key={type}
              type="button"
              className={cn(isSelected && 'selected')}
              onClick={() => toggle(type)}
            >
              <Icon size={14} />
              <span>{label}</span>
              <Check size={12} className="interaction-check" />
            </button>
          )
        })}
      </div>

      <div className="interaction-footer">
        <span><ShieldCheck size={14} />仅在本机存储</span>
        <div>
          <button className="ghost-button" type="button" onClick={onClose}>取消</button>
          <button className="primary-small" type="button" onClick={() => void save()} disabled={busy}>
            {busy ? '保存中...' : '确认保存'}
          </button>
        </div>
      </div>
    </div>
  )
}

function CleanSparkle({ size = 20, className, style }: { size?: number; className?: string; style?: React.CSSProperties }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="currentColor"
      className={className}
      style={{ display: 'block', ...style }}
    >
      <path d="M12 2C12 7.52285 7.52285 12 2 12C7.52285 12 12 16.4771 12 22C12 16.4771 16.4771 12 22 12C16.4771 12 12 7.52285 12 2Z" />
    </svg>
  )
}

function InstructionComposer({ compact = false, onApplied, notify }: {
  compact?: boolean
  onApplied?: () => void
  notify: (text: string, tone?: 'success' | 'error' | 'info') => void
}) {
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [parsed, setParsed] = useState<ParsedInstruction | null>(null)
  const [applied, setApplied] = useState(false)

  const parse = async (event: FormEvent) => {
    event.preventDefault()
    if (!text.trim() || busy) return
    setBusy(true)
    try {
      const result = await api.parseInstruction(text.trim(), compact ? 'next_run' : 'persistent')
      setParsed(result)
      setApplied(false)
      if (result.actions.length === 0) {
        notify('没有识别出明确规则，可尝试具体指出 UP、标签或时长', 'info')
      }
    } catch (error) {
      notify(humanError(error), 'error')
    } finally {
      setBusy(false)
    }
  }

  const confirm = async () => {
    if (!parsed || busy) return
    setBusy(true)
    try {
      await api.confirmInstruction(parsed.parseId, parsed.actions)
      setApplied(true)
      notify('偏好规则已成功应用')
      onApplied?.()
    } catch (error) {
      notify(humanError(error), 'error')
    } finally {
      setBusy(false)
    }
  }

  const undo = async () => {
    if (!parsed || busy) return
    setBusy(true)
    try {
      await api.undoInstruction(parsed.parseId)
      setApplied(false)
      setParsed(null)
      setText('')
      notify('已撤销本次规则应用', 'info')
      onApplied?.()
    } catch (error) {
      notify(humanError(error), 'error')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className={cn('instruction-composer', compact && 'compact')}>
      <div className="composer-heading">
        <div className="spark-icon"><CleanSparkle size={20} /></div>
        <div>
          <strong>{compact ? '告诉 Cocoon 这轮想看什么' : '自然语言输入你的偏好与过滤指令'}</strong>
          <span>{compact ? '将优先调整下一轮推荐流' : '支持题材、UP主、视频时长、风格等表达'}</span>
        </div>
      </div>

      <form className="composer-form" onSubmit={(e) => void parse(e)}>
        <input
          value={text}
          onChange={(e) => setText(e.target.value)}
          placeholder="例如：多看数码测评、少一点工业MC、排除时长小于3分钟的短视频"
          disabled={busy}
        />
        <button type="submit" disabled={busy || !text.trim()}>
          {busy ? <LoaderCircle className="spin" size={16} /> : <Send size={16} />}
          <span>理解指令</span>
        </button>
      </form>

      {parsed && (
        <div className={cn('parse-card', applied && 'applied')}>
          <div className="parse-top">
            <div>
              <span className="confidence-label">
                解析把握 {pct(parsed.parseConfidence)}
                {parsed.parser && <em className={cn('parser-badge', parsed.parser === 'fallback' && 'local')}>{parsed.parser === 'fallback' ? '本地关键词解析' : 'DeepSeek 语义解析'}</em>}
              </span>
              <strong>{parsed.clarification || parsed.actions.map((item) => item.summary).join('；') || '未拆出可执行动作'}</strong>
            </div>
            <button className="close-button" onClick={() => setParsed(null)} aria-label="关闭"><X size={17} /></button>
          </div>

          {parsed.actions.length > 0 && (
            <div className="parse-actions">
              {parsed.actions.map((action) => (
                <span key={action.actionId} className={cn('action-chip', action.direction)}>
                  {action.direction === 'negative' ? '减少' : '增加'} · {action.target}
                  <small>{action.lifecycle === 'next_feed' ? '（仅下一轮）' : '（长期有效）'}</small>
                </span>
              ))}
            </div>
          )}

          <div className="parse-footer">
            <span>
              {applied ? (
                <><Check size={15} /> 规则已生效</>
              ) : parsed.parseConfidence < 0.6 ? (
                '解析把握较低，建议补充更清晰的表述后重试'
              ) : (
                '解析完成，确认后将写入本地偏好状态机'
              )}
            </span>
            <div>
              {applied ? (
                <button className="text-button" onClick={() => void undo()} disabled={busy}><Undo2 size={15} />撤销应用</button>
              ) : (
                <button className="primary-small" onClick={() => void confirm()} disabled={busy || parsed.actions.length === 0}>
                  <Check size={15} />确认应用
                </button>
              )}
            </div>
          </div>
        </div>
      )}
    </section>
  )
}

function QuestionCard({ question, onDone, notify }: { question: AnomalyQuestion; onDone: () => void; notify: (text: string, tone?: 'success' | 'error' | 'info') => void }) {
  const [busy, setBusy] = useState(false)
  const answer = async (optionId: string) => {
    setBusy(true)
    try {
      await api.answerQuestion(question.id, optionId)
      notify('已记录反馈，这会帮助算法区分题材与风格')
      onDone()
    } catch (error) { notify(humanError(error), 'error') } finally { setBusy(false) }
  }
  const ignore = async () => {
    setBusy(true)
    try { await api.ignoreQuestion(question.id); onDone(); notify('已跳过，今天不会再追问', 'info') }
    catch (error) { notify(humanError(error), 'error') } finally { setBusy(false) }
  }
  return (
    <aside className="question-card" aria-label="推荐原因提问">
      <div className="question-mark"><MessageCircleQuestion size={24} /></div>
      <div className="question-content">
        <span className="eyebrow">行为校准追问</span>
        <h3>{question.text}</h3>
        {question.context && <p>{question.context}</p>}
        <div className="question-options">
          {question.options.map((option) => (
            <button key={option.id} onClick={() => void answer(option.id)} disabled={busy}>
              <strong>{option.label}</strong>
              {option.detail && <span>{option.detail}</span>}
            </button>
          ))}
        </div>
        <button className="skip-question" onClick={() => void ignore()} disabled={busy}>暂时跳过</button>
      </div>
    </aside>
  )
}

function PreferencesPage({ notify }: { notify: (text: string, tone?: 'success' | 'error' | 'info') => void }) {
  const [data, setData] = useState<PreferenceCollection | null>(null)
  const [filter, setFilter] = useState<'all' | 'active' | 'inactive'>('all')
  const [rollback, setRollback] = useState<RollbackPreview | null>(null)
  const [rollbackOpen, setRollbackOpen] = useState(false)
  const [modalOpen, setModalOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [rollbackTarget, setRollbackTarget] = useState(() => {
    const date = new Date(Date.now() - 7 * 24 * 3_600_000)
    const local = new Date(date.getTime() - date.getTimezoneOffset() * 60_000)
    return local.toISOString().slice(0, 16)
  })

  const load = useCallback(() => {
    return api.getPreferences().then(setData).catch((error) => notify(humanError(error), 'error'))
  }, [notify])

  useEffect(() => { void load() }, [load])

  const visible = data?.items.filter((item) => {
    const isActive = item.active !== false && item.status !== 'sleeping'
    if (filter === 'active') return isActive
    if (filter === 'inactive') return !isActive
    return true
  }) || []

  const previewRollback = async () => {
    setBusy(true)
    try {
      const target = new Date(rollbackTarget).toISOString()
      setRollback(await api.rollbackPreview(target))
      setRollbackOpen(true)
    } catch (error) { notify(humanError(error), 'error') } finally { setBusy(false) }
  }

  const applyRollback = async () => {
    if (!rollback) return
    setBusy(true)
    try {
      await api.rollback(rollback)
      setRollbackOpen(false)
      notify('已追加补偿事件，历史观看与曝光数据保持不变')
      void load()
    } catch (error) { notify(humanError(error), 'error') } finally { setBusy(false) }
  }

  const handleToggle = async (pref: Preference) => {
    try {
      await api.togglePreference(pref.id)
      notify(pref.active !== false ? `已停用「${pref.label}」` : `已开启「${pref.label}」`)
      void load()
    } catch (error) {
      notify(humanError(error), 'error')
    }
  }

  const handleDelete = async (pref: Preference) => {
    try {
      await api.deletePreference(pref.id)
      notify(`已删除规则「${pref.label}」`, 'info')
      void load()
    } catch (error) {
      notify(humanError(error), 'error')
    }
  }

  return (
    <div className="page-stack">
      <InstructionComposer onApplied={() => void load()} notify={notify} />

      <section className="governance-summary">
        <div className="governance-card">
          <span className="summary-icon pink"><SlidersHorizontal /></span>
          <div>
            <strong>{data?.items.filter((item) => item.active !== false && item.status !== 'sleeping').length ?? '—'}</strong>
            <small>生效中的偏好与规则</small>
          </div>
        </div>
        <div className="governance-card">
          <span className="summary-icon amber"><EyeOff /></span>
          <div>
            <strong>{data?.items.filter((item) => item.hardFilter).length ?? '—'}</strong>
            <small>强硬过滤规则</small>
          </div>
        </div>
        <div className="governance-card">
          <span className="summary-icon blue"><History /></span>
          <div>
            <strong>{data?.items.reduce((sum, item) => sum + item.events.length, 0) ?? '—'}</strong>
            <small>事件溯源记录</small>
          </div>
        </div>
        <div className="governance-card" style={{ justifyContent: 'space-between' }}>
          <div>
            <span className="eyebrow" style={{ marginBottom: '2px' }}>时光机</span>
            <small>回档到历史任意时刻</small>
          </div>
          <button className="primary-small" onClick={() => setRollbackOpen(true)}>
            <RotateCcw size={15} />
            <span>回档</span>
          </button>
        </div>
      </section>

      <div className="pref-toolbar">
        <div className="filter-row">
          <div className="segmented small">
            {([['all', '全部规则'], ['active', '生效中'], ['inactive', '已停用']] as const).map(([value, label]) => (
              <button key={value} className={cn(filter === value && 'active')} onClick={() => setFilter(value)}>{label}</button>
            ))}
          </div>
          <span>更新于 {formatTime(data?.projectedAt)}</span>
        </div>

        <button className="primary-small" onClick={() => setModalOpen(true)}>
          <Plus size={15} />
          <span>手动添加规则</span>
        </button>
      </div>

      {!data ? (
        <PreferenceSkeleton />
      ) : visible.length ? (
        <div className="preference-list">
          {visible.map((preference) => (
            <PreferenceCard
              preference={preference}
              key={preference.id}
              onToggle={() => void handleToggle(preference)}
              onDelete={() => void handleDelete(preference)}
            />
          ))}
        </div>
      ) : (
        <EmptyState icon={<Search />} title="这里还没有规则" detail="试着在上方输入一句偏好指令，或点击「手动添加规则」。" />
      )}

      {modalOpen && (
        <ManualRuleModal
          onClose={() => setModalOpen(false)}
          onSuccess={() => {
            setModalOpen(false)
            notify('已成功创建新偏好规则')
            void load()
          }}
          notify={notify}
        />
      )}

      {rollbackOpen && (
        <div className="drawer-backdrop" onMouseDown={(e) => { if (e.currentTarget === e.target) setRollbackOpen(false) }}>
          <section className="rollback-drawer" role="dialog" aria-modal="true" aria-label="偏好时光机回档">
            <div className="drawer-handle" />
            <div className="drawer-title">
              <div>
                <span className="eyebrow">偏好时光机</span>
                <h2>回到过去某一时刻的偏好状态</h2>
              </div>
              <button className="close-button" onClick={() => setRollbackOpen(false)}><X /></button>
            </div>

            <div style={{ display: 'flex', flexDirection: 'column', gap: '10px', marginTop: '14px' }}>
              <label style={{ fontSize: '13px', fontWeight: 600 }}>
                选择目标时刻：
                <input
                  type="datetime-local"
                  value={rollbackTarget}
                  max={new Date(Date.now() - new Date().getTimezoneOffset() * 60_000).toISOString().slice(0, 16)}
                  onChange={(e) => setRollbackTarget(e.target.value)}
                  style={{ width: '100%', marginTop: '6px', height: '42px', padding: '0 12px', border: '1px solid var(--line-strong)', borderRadius: '10px', fontSize: '13px' }}
                />
              </label>
              <button className="secondary-button" onClick={() => void previewRollback()} disabled={busy}>
                <RotateCcw size={16} />
                <span>生成回档差异预览</span>
              </button>
            </div>

            {rollback && (
              <>
                <div className="rollback-fact">
                  <ShieldCheck size={20} />
                  <p>系统将基于事件溯源机制追加补偿事件，不会删除历史真实的曝光和观看记录。</p>
                </div>
                <div className="change-list">
                  {rollback.changes.length === 0 ? (
                    <div style={{ padding: '12px', textAlign: 'center', color: 'var(--muted)', fontSize: '12px' }}>目标时刻与当前状态一致，无需回档变更</div>
                  ) : rollback.changes.map((change) => (
                    <div className="change-row" key={`${change.preferenceId}-${change.label}`}>
                      <strong>{change.label}</strong>
                      <span><del>{change.from}</del><ChevronRight size={15} />{change.to}</span>
                    </div>
                  ))}
                </div>
                <div className="drawer-footer">
                  <button className="secondary-button" onClick={() => setRollbackOpen(false)}>取消</button>
                  <button className="danger-button" onClick={() => void applyRollback()} disabled={busy || rollback.changes.length === 0}>
                    {busy ? <LoaderCircle className="spin" /> : <RotateCcw />}
                    <span>确认追加 {rollback.eventCount} 条补偿事件</span>
                  </button>
                </div>
              </>
            )}
          </section>
        </div>
      )}
    </div>
  )
}

function PreferenceCard({ preference, onToggle, onDelete }: {
  preference: Preference
  onToggle: () => void
  onDelete: () => void
}) {
  const [expanded, setExpanded] = useState(false)
  const isSleeping = preference.status === 'sleeping' || preference.active === false
  const direction = preference.direction === 'negative' ? '减少' : '增加'
  const confidenceLabel = preference.confidence >= 0.75 ? '高可信度 · 稳定生效' : preference.confidence >= 0.55 ? '中等把握 · 正在学习' : '观察中 · 影响温和'
  const scopeTypeLabel = preference.scopeType === 'up' ? 'UP主' : preference.scopeType === 'tname' ? '分区' : preference.scopeType === 'duration' ? '时长' : preference.scopeType === 'semantic' ? '语义' : '标签'

  return (
    <article className={cn('preference-card', isSleeping && 'is-sleeping')}>
      <div className="preference-main">
        <div
          className={cn('direction-mark', preference.direction)}
          onClick={() => setExpanded((v) => !v)}
          title={preference.direction === 'negative' ? '负偏好' : '正偏好'}
        >
          {preference.direction === 'negative' ? '−' : '+'}
        </div>

        <div className="preference-copy" onClick={() => setExpanded((v) => !v)}>
          <div className="preference-heading">
            <h3>{preference.label}</h3>
            <span className="scope-badge">{scopeTypeLabel}</span>
            {preference.hardFilter && <span className="state-chip danger">🚫 强硬排除</span>}
            <span className={cn('state-chip', isSleeping ? 'sleeping' : preference.confidence < 0.6 ? 'weak' : '')}>
              {isSleeping ? '已停用' : preference.confidence >= 0.75 ? '生效中' : '积累中'}
            </span>
          </div>

          <p>
            {preference.hardFilter ? '彻底排除命中内容' : `${direction}推荐 · 来源：${preference.source}`}
            {preference.lifecycle === 'temporary' || preference.lifecycle === 'next_feed' ? ' · 仅下一轮' : ' · 长期有效'}
          </p>

          <div className="confidence-row">
            <div className="confidence-track">
              <span style={{ width: `${Math.min(100, preference.confidence * 100)}%` }} />
            </div>
            <strong>{confidenceLabel}</strong>
            <small>({pct(preference.confidence)})</small>
          </div>
        </div>

        <div className="preference-actions-inline">
          <button
            type="button"
            className={cn('toggle', 'pref-toggle', preference.active !== false && 'on')}
            onClick={(e) => { e.stopPropagation(); onToggle() }}
            title={preference.active !== false ? '点击停用' : '点击开启'}
          >
            <span />
          </button>
          <button
            type="button"
            className="icon-button"
            style={{ width: '32px', height: '32px' }}
            onClick={(e) => { e.stopPropagation(); onDelete() }}
            title="删除此规则"
          >
            <Trash2 size={15} />
          </button>
          <ChevronDown
            className={cn('rotated-indicator', expanded && 'rotated')}
            size={18}
            onClick={() => setExpanded((v) => !v)}
            style={{ color: 'var(--subtle)', cursor: 'pointer', transition: 'transform .2s' }}
          />
        </div>
      </div>

      {expanded && (
        <div className="preference-detail">
          <div className="human-feedback-box">
            <strong>算法置信依据</strong>
            <p>
              这项偏好经过了本地 {preference.evidenceCount} 次观看/互动事实的交叉校准。置信度根据你在相关视频上的真实停留、完播和明确反馈自动更新，无需担心偶尔一次手滑影响整个流。
            </p>
          </div>

          <div className="timeline">
            {preference.events.length === 0 ? (
              <div style={{ color: 'var(--muted)', fontSize: '12px' }}>暂无时间轴事件</div>
            ) : preference.events.map((event) => (
              <div className="timeline-item" key={event.id}>
                <span className="timeline-dot" />
                <div>
                  <strong>{event.type.replaceAll('_', ' ')}</strong>
                  <p>{event.summary}</p>
                  <small>{formatTime(event.createdAt)}</small>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </article>
  )
}

function ManualRuleModal({ onClose, onSuccess, notify }: {
  onClose: () => void
  onSuccess: () => void
  notify: (text: string, tone?: 'success' | 'error' | 'info') => void
}) {
  const [polarity, setPolarity] = useState<'positive' | 'negative'>('positive')
  const [scopeType, setScopeType] = useState<ManualPreferenceInput['scope_type']>('tag')
  const [scopeValue, setScopeValue] = useState('')
  const [hardFilter, setHardFilter] = useState(false)
  const [lifecycle, setLifecycle] = useState<'persistent' | 'next_run'>('persistent')
  const [busy, setBusy] = useState(false)

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    if (!scopeValue.trim() || busy) return
    setBusy(true)
    try {
      await api.createManualPreference({
        polarity,
        scope_type: scopeType,
        scope_value: scopeValue.trim(),
        hard_filter: hardFilter,
        lifecycle,
        weight: hardFilter ? 1.0 : polarity === 'positive' ? 0.7 : -0.7,
      })
      onSuccess()
    } catch (error) {
      notify(humanError(error), 'error')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="modal-backdrop" onMouseDown={(e) => { if (e.currentTarget === e.target) onClose() }}>
      <div className="modal-dialog" role="dialog" aria-modal="true" aria-label="手动添加规则">
        <div className="modal-title">
          <h2>手动添加偏好与规则</h2>
          <button className="close-button" onClick={onClose}><X size={18} /></button>
        </div>

        <form className="modal-form" onSubmit={(e) => void submit(e)}>
          <div className="form-field-row">
            <div className="form-field">
              <label>规则作用维度</label>
              <select value={scopeType} onChange={(e) => setScopeType(e.target.value as ManualPreferenceInput['scope_type'])}>
                <option value="tag">视频标签 (Tag)</option>
                <option value="up">UP 主昵称/MID</option>
                <option value="tname">视频主分区 (Category)</option>
                <option value="duration">视频时长 (如 &lt; 3分钟)</option>
                <option value="semantic">语义概念</option>
              </select>
            </div>

            <div className="form-field">
              <label>偏好方向</label>
              <select
                value={hardFilter ? 'hard' : polarity}
                onChange={(e) => {
                  if (e.target.value === 'hard') {
                    setHardFilter(true)
                    setPolarity('negative')
                  } else {
                    setHardFilter(false)
                    setPolarity(e.target.value as 'positive' | 'negative')
                  }
                }}
              >
                <option value="positive">优先推荐 (正偏好)</option>
                <option value="negative">减少推荐 (负偏好)</option>
                <option value="hard">🚫 彻底排除 (强过滤)</option>
              </select>
            </div>
          </div>

          <div className="form-field">
            <label>规则内容</label>
            <input
              value={scopeValue}
              onChange={(e) => setScopeValue(e.target.value)}
              placeholder="例如：原神、影视解说、老番茄、数码评测"
              required
            />
          </div>

          <div className="form-field">
            <label>生效周期</label>
            <select value={lifecycle} onChange={(e) => setLifecycle(e.target.value as 'persistent' | 'next_run')}>
              <option value="persistent">长期有效（直到手动修改或删除）</option>
              <option value="next_run">仅下一轮推荐生效</option>
            </select>
          </div>

          <div className="modal-footer">
            <button className="secondary-button" type="button" onClick={onClose}>取消</button>
            <button className="primary-small" type="submit" disabled={busy || !scopeValue.trim()}>
              {busy ? '正在保存...' : '确认添加'}
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}

function PreferenceSkeleton() {
  return <div className="preference-list">{Array.from({ length: 3 }).map((_, i) => <div className="preference-card skeleton-pref" key={i}><div className="skeleton line wide" /><div className="skeleton line" /></div>)}</div>
}

function InsightsPage({ active, notify }: { active: boolean; notify: (text: string, tone?: 'success' | 'error' | 'info') => void }) {
  const [metrics, setMetrics] = useState<Metrics | null>(null)
  const [phaseBusy, setPhaseBusy] = useState(false)

  useEffect(() => {
    if (active) void api.getMetrics().then(setMetrics)
  }, [active])

  if (!metrics) return <div className="page-stack"><InsightsSkeleton /></div>

  const maxRatings = Math.max(...metrics.satisfaction.daily.map((day) => day.ratings), 1)
  const shadowReady = metrics.activeDays >= 5 && metrics.validImpressions >= 300 && metrics.attributedWatches >= 30
  const rerankReady = (metrics.relativeLift ?? 0) >= 0.05 && (metrics.winProbability ?? 0) >= 0.95

  return (
    <div className="page-stack">
      <section className="metric-grid">
        <MetricCard icon={<ThumbsUp />} tone="pink" label="值得看率" value={metrics.satisfaction.worthRate === null ? '待积累' : pct(metrics.satisfaction.worthRate)} detail={`${metrics.satisfaction.rated} 次直接评价，不含未观看曝光`} />
        <MetricCard icon={<Play />} tone="green" label="平均观看投入" value={metrics.engagement.averageWatchReward === null ? '待积累' : pct(metrics.engagement.averageWatchReward)} detail={`仅计算 ${metrics.engagement.outcomes} 个有效观看结果`} />
        <MetricCard icon={<Eye />} tone="blue" label="结果覆盖率" value={pct(metrics.engagement.coverageRate)} detail={`${metrics.engagement.outcomes}/${metrics.engagement.seriousImpressions} 次严肃曝光有观看结果`} />
        <MetricCard icon={<TrendingUp />} tone="amber" label="推荐效用" value={pct(metrics.utility.score)} detail="无有效结果的严肃曝光记 0，仅用于排序实验" />
      </section>

      <div className="insight-grid">
        <section className="panel chart-panel">
          <div className="section-title">
            <div>
              <h2>近 7 日值得看率</h2>
              <p>柱状为直接评价数；没有直接评价的日期保留为空缺</p>
            </div>
            <span className="legend"><i />值得看率</span>
          </div>
          <div className="reward-chart">
            {metrics.satisfaction.daily.map((day) => (
              <div className="chart-column" key={day.date}>
                <div className="bar-space">
                  {day.ratings > 0 && <span className="impression-bar" style={{ height: `${Math.max(14, (day.ratings / maxRatings) * 100)}%` }} />}
                  {day.worthRate !== null && <i className="reward-point" style={{ bottom: `${day.worthRate * 100}%` }} title={`值得看率 ${pct(day.worthRate)}`} />}
                </div>
                <strong>{day.worthRate === null ? '—' : pct(day.worthRate)}</strong>
                <small>{day.date.slice(5)}</small>
              </div>
            ))}
          </div>
        </section>

        <section className="panel reason-panel">
          <div className="section-title">
            <div>
              <h2>高频兴趣与触发原因</h2>
              <p>最近为你匹配的推荐构成</p>
            </div>
            <Lightbulb size={20} />
          </div>
          <div className="reason-bars">
            {metrics.reasons.length === 0 ? (
              <div style={{ color: 'var(--muted)', fontSize: '13px' }}>正在积累你的浏览兴趣...</div>
            ) : metrics.reasons.map((reason) => (
              <div key={reason.label}>
                <div>
                  <span>{reason.label}</span>
                  <strong>{reason.value}%</strong>
                </div>
                <div className="reason-track"><span style={{ width: `${reason.value}%` }} /></div>
              </div>
            ))}
          </div>
        </section>
      </div>

      <section className="panel phase-panel">
        <div className="section-title">
          <div>
            <h2>算法成长阶段</h2>
            <p>Cocoon 根据数据充分度与效果验证，透明分阶段推进推荐介入程度</p>
          </div>
          <span className="phase-badge">当前运行：{metrics.phaseLabel || metrics.phase}</span>
        </div>

        <div className="phase-steps">
          <PhaseStep
            number="01"
            title="影子观察期 (Shadow)"
            active={metrics.phase === 'shadow'}
            complete={shadowReady}
            detail={`本地学习：已记录 ${metrics.activeDays}/5 天 · ${metrics.validImpressions}/300 曝光 · ${metrics.attributedWatches}/30 观看`}
          />
          <PhaseStep
            number="02"
            title="对比实验期 (Interleaving)"
            active={metrics.phase === 'interleave'}
            complete={metrics.phase === 'rerank'}
            detail="算法重排与原序双盲交织，验证推荐效用是否切实优于官方原序"
          />
          <PhaseStep
            number="03"
            title="智能重排期 (Rerank)"
            active={metrics.phase === 'rerank'}
            complete={rerankReady}
            detail={`全面由本地模型与明确偏好驱动排序 · 相对原序提升 ${pct(metrics.relativeLift || 0)}`}
          />
        </div>

        <div style={{ marginTop: '1rem', display: 'flex', alignItems: 'center', gap: '0.8rem', flexWrap: 'wrap' }}>
          {metrics.phase !== 'rerank' && (
            <button
              className="secondary-button"
              disabled={phaseBusy}
              onClick={() => {
                setPhaseBusy(true)
                void api.setPhaseOverride('mine').then(() => {
                  notify('已手动开启智能重排模式', 'success')
                  void api.getMetrics().then(setMetrics)
                }).catch((error) => notify(humanError(error), 'error')).finally(() => setPhaseBusy(false))
              }}
            >
              直接体验全量智能重排
            </button>
          )}
          <button
            className="ghost-button"
            disabled={phaseBusy}
            onClick={() => {
              setPhaseBusy(true)
              void api.setPhaseOverride(null).then(() => {
                notify('已恢复算法自动阶段流转', 'info')
                void api.getMetrics().then(setMetrics)
              }).catch((error) => notify(humanError(error), 'error')).finally(() => setPhaseBusy(false))
            }}
          >
            恢复自动判定
          </button>
        </div>
      </section>
    </div>
  )
}

function MetricCard({ icon, tone, label, value, detail }: { icon: ReactNode; tone: string; label: string; value: string; detail: string }) {
  return (
    <div className="metric-card">
      <span className={cn('metric-icon', tone)}>{icon}</span>
      <div>
        <span>{label}</span>
        <strong>{value}</strong>
        <small>{detail}</small>
      </div>
    </div>
  )
}

function PhaseStep({ number, title, active, complete, detail }: { number: string; title: string; active: boolean; complete: boolean; detail: string }) {
  return (
    <div className={cn('phase-step', active && 'active', complete && 'complete')}>
      <span className="phase-number">{complete ? <Check size={18} /> : number}</span>
      <div>
        <strong>{title}</strong>
        <p>{detail}</p>
      </div>
      <span className="phase-status">{complete ? '已达标' : active ? '进行中' : '待解锁'}</span>
    </div>
  )
}

function InsightsSkeleton() {
  return (
    <>
      <div className="metric-grid">
        {Array.from({ length: 4 }).map((_, i) => (
          <div className="metric-card skeleton-pref" key={i}><div className="skeleton line wide" /><div className="skeleton line" /></div>
        ))}
      </div>
      <div className="panel skeleton-chart skeleton" />
    </>
  )
}

function SettingsPage({ health, setHealth, notify }: { health: SystemHealth | null; setHealth: (value: SystemHealth) => void; notify: (text: string, tone?: 'success' | 'error' | 'info') => void }) {
  const [manual, setManual] = useState('')
  const [manualBusy, setManualBusy] = useState(false)
  const [cloudOpen, setCloudOpen] = useState(false)
  const [cloudBusy, setCloudBusy] = useState<'deepseek' | 'kimi' | null>(null)
  const [probeBusy, setProbeBusy] = useState(false)
  const forcedFixture = fixtureMode()

  const toggleFixture = () => {
    setFixtureMode(!forcedFixture)
    notify(!forcedFixture ? '已切换到演示数据' : '已切回本地服务，正在重新连接', 'info')
    window.setTimeout(() => window.location.reload(), 500)
  }

  const refreshHealth = async () => {
    try { setHealth(await api.getHealth()); notify('健康状态已刷新') } catch (error) { notify(humanError(error), 'error') }
  }

  const importManual = async (event: FormEvent) => {
    event.preventDefault()
    if (!manual.trim()) return
    setManualBusy(true)
    try {
      const result = await api.importCandidate(manual.trim())
      if (!result.accepted) throw new Error(result.message || '没有识别到有效的 BVID 或链接')
      notify(result.message || '已加入下一轮候选池')
      setManual('')
    } catch (error) { notify(humanError(error), 'error') } finally { setManualBusy(false) }
  }

  const toggleCloud = async (provider: 'deepseek' | 'kimi') => {
    const deepseekEnabled = health?.llm?.deepseek?.state === 'enabled'
    const kimiEnabled = health?.llm?.kimi?.state === 'enabled'
    const nextEnabled = provider === 'deepseek' ? !deepseekEnabled : !kimiEnabled
    setCloudBusy(provider)
    try {
      await api.updateCloudSettings(
        provider === 'deepseek' ? !deepseekEnabled : deepseekEnabled,
        provider === 'kimi' ? !kimiEnabled : kimiEnabled,
      )
      notify(nextEnabled ? `已开启 ${provider} 辅助解析` : `已关闭 ${provider}，退回本地解析`)
      await refreshHealth()
    } catch (error) { notify(humanError(error), 'error') } finally { setCloudBusy(null) }
  }

  const triggerProbe = async () => {
    setProbeBusy(true)
    try {
      const result = await api.probeProvider()
      notify(`探测完成，成功获取 ${result.candidate_count} 条候选`)
      await refreshHealth()
    } catch (error) { notify(humanError(error), 'error') } finally { setProbeBusy(false) }
  }

  return (
    <div className="page-stack">
      <section className="panel">
        <div className="section-title">
          <div>
            <h2>服务组件健康状况</h2>
            <p>Cocoon 完全基于本地运行与本地 SQLite，保护浏览隐私</p>
          </div>
          <button className="icon-button" onClick={() => void refreshHealth()} title="刷新状态"><RefreshCw size={17} /></button>
        </div>

        <div className="health-grid">
          <HealthItem icon={<Home />} status={health?.overall === 'healthy' ? 'good' : 'warn'} title="本地服务" detail={health?.version || 'Cocoon 0.1.0'} />
          <HealthItem icon={<ShieldCheck />} status={health?.provider?.state === 'healthy' ? 'good' : 'warn'} title="B站读取安全网" detail={health?.provider?.label || health?.provider?.state || '正常'} />
          <HealthItem icon={<History />} status="good" title="SQLite 本地数据库" detail={health?.database?.detail || 'WAL模式 · 读写正常'} />
          <HealthItem icon={<CleanSparkle size={18} />} status={health?.llm?.cloudEnabled ? 'good' : 'good'} title="指令解析模型" detail={health?.llm?.cloudEnabled ? '云端模型已配置' : '本地规则兜底'} />
        </div>

        {health?.provider?.state === 'probe_required' && (
          <div className="inline-risk">
            <CircleAlert size={18} />
            <div style={{ flex: 1 }}>
              <strong>B 站读取适配器需要一次人工探测</strong>
              <p>为了保障账号安全，适配器在首次启动或长时间未活动后会等待一次人工确认。</p>
            </div>
            <button className="primary-small" onClick={() => void triggerProbe()} disabled={probeBusy}>
              {probeBusy ? <LoaderCircle className="spin" size={15} /> : <Zap size={15} />}
              <span>开始探测</span>
            </button>
          </div>
        )}
      </section>

      <div className="settings-grid">
        <section className="panel">
          <div className="section-title">
            <div>
              <h2>手动添加单个候选</h2>
              <p>直接输入 B 站视频链接或 BVID 注入候选池</p>
            </div>
            <Import size={20} />
          </div>
          <form className="manual-form" onSubmit={(e) => void importManual(e)}>
            <input
              value={manual}
              onChange={(e) => setManual(e.target.value)}
              placeholder="BV1xx411c7mD 或 https://www.bilibili.com/video/BV..."
              disabled={manualBusy}
            />
            <button type="submit" disabled={manualBusy || !manual.trim()}>
              {manualBusy ? <LoaderCircle className="spin" size={16} /> : <Plus size={16} />}
              <span>加入候选池</span>
            </button>
          </form>
          <span className="form-hint">输入的视频将在下一轮被本地偏好模型评估并参与排序。</span>
        </section>

        <section className="panel">
          <div className="section-title">
            <div>
              <h2>演示模式</h2>
              <p>无需连接本地服务端即可体验前端完整交互</p>
            </div>
            <Eye size={20} />
          </div>
          <div className="setting-line">
            <div>
              <strong>开启演示数据模式</strong>
              <p>适合离线演示或无后端环境体验</p>
            </div>
            <button type="button" className={cn('toggle', forcedFixture && 'on')} onClick={toggleFixture}>
              <span />
            </button>
          </div>
        </section>

        <section className="panel wide">
          <button className="cloud-heading" type="button" onClick={() => setCloudOpen((v) => !v)}>
            <div className="cloud-title">
              <CleanSparkle size={22} style={{ color: 'var(--pink)' }} />
              <div>
                <h2>大模型辅助解析与隐私边界</h2>
                <p>仅用于解析自然语言指令；用户 Cookie、UID、密码永不离开本机</p>
              </div>
            </div>
            <ChevronDown className={cloudOpen ? 'rotated' : ''} size={20} />
          </button>

          {cloudOpen && (
            <div className="cloud-detail">
              <div className="never-cloud">
                <ShieldCheck size={22} />
                <div>
                  <strong>零凭据出境承诺</strong>
                  <p>当开启云端模型时，仅将你输入的这句自然语言发送给模型拆解动作；你的个人信息、历史记录与登录凭据全部保留在本地 SQLite 中。</p>
                </div>
              </div>

              <div className="model-row">
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                  <strong>DeepSeek 模型辅助</strong>
                  <button
                    type="button"
                    className={cn('toggle', health?.llm?.deepseek?.state === 'enabled' && 'on')}
                    onClick={() => void toggleCloud('deepseek')}
                    disabled={cloudBusy !== null}
                  >
                    <span />
                  </button>
                </div>
                <span>模型版本: {health?.llm?.deepseek?.model || 'deepseek-v4-flash'}</span>
                <small>更擅长长句与复杂否定条件拆解</small>
              </div>

              <div className="model-row">
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                  <strong>Kimi 模型辅助</strong>
                  <button
                    type="button"
                    className={cn('toggle', health?.llm?.kimi?.state === 'enabled' && 'on')}
                    onClick={() => void toggleCloud('kimi')}
                    disabled={cloudBusy !== null}
                  >
                    <span />
                  </button>
                </div>
                <span>模型版本: {health?.llm?.kimi?.model || 'kimi-k2.6'}</span>
                <small>备用语义理解渠道</small>
              </div>
            </div>
          )}
        </section>
      </div>
    </div>
  )
}

function HealthItem({ icon, status, title, detail }: { icon: ReactNode; status: 'good' | 'warn'; title: string; detail: string }) {
  return (
    <div className="health-item">
      <div className={cn('health-item-icon', status)}>{icon}</div>
      <div>
        <strong>{title}</strong>
        <p>{detail}</p>
      </div>
      <span className={cn('mini-state', status)}>{status === 'good' ? '正常' : '待确认'}</span>
    </div>
  )
}

function EmptyState({ icon, title, detail }: { icon: ReactNode; title: string; detail: string }) {
  return (
    <div className="empty-state">
      <span>{icon}</span>
      <h3>{title}</h3>
      <p>{detail}</p>
    </div>
  )
}
