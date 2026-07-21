import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react'
import {
  Activity,
  ArrowLeft,
  BadgeCheck,
  BarChart3,
  BookOpen,
  Bookmark,
  Check,
  ChevronDown,
  ChevronRight,
  CircleAlert,
  Clock3,
  Coins,
  ExternalLink,
  Eye,
  EyeOff,
  Gauge,
  Heart,
  History,
  Home,
  Import,
  Info,
  Lightbulb,
  LoaderCircle,
  MessageCircleQuestion,
  MessageCircle,
  MoreHorizontal,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  Send,
  Settings,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  ThumbsDown,
  ThumbsUp,
  TrendingUp,
  Undo2,
  UserRound,
  UserPlus,
  Vote,
  WifiOff,
  X,
  Zap,
} from 'lucide-react'
import { api, fixtureMode, setFixtureMode } from './api'
import { enqueueEvent, flushEvents, overlayPendingInteractions, type EventSyncResult } from './eventQueue'
import { armWatchEstimate, disarmWatchEstimate } from './watchEstimate'
import type {
  AnomalyQuestion,
  AppRoute,
  FeedCandidate,
  FeedFilterStatus,
  FeedRun,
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
  { id: 'instructions', label: '告诉 Cocoon', short: '指令', icon: Sparkles },
  { id: 'preferences', label: '偏好治理', short: '偏好', icon: SlidersHorizontal },
  { id: 'insights', label: '洞察指标', short: '洞察', icon: BarChart3 },
  { id: 'settings', label: '设置与健康', short: '设置', icon: Settings },
]

const titles: Record<AppRoute, { title: string; eyebrow: string }> = {
  feed: { title: '为你重新看看', eyebrow: '今日推荐' },
  instructions: { title: '说说你现在想看什么', eyebrow: '自然语言指令' },
  preferences: { title: '你可以随时改变主意', eyebrow: '偏好治理' },
  insights: { title: '推荐正在怎样变好', eyebrow: '本地洞察' },
  settings: { title: '保持连接，也保持边界', eyebrow: '系统设置' },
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
const modeLabel = (mode?: string) => mode === 'mine' || mode === 'rerank'
  ? '智能重排'
  : mode === 'interleaving' || mode === 'interleave'
    ? '对比实验'
    : '原序观察'

function routeFromHash(): AppRoute {
  const value = window.location.hash.replace(/^#\/?/, '') as AppRoute
  return routes.some((route) => route.id === value) ? value : 'feed'
}

function App() {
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
        {route === 'feed' && <FeedPage notify={notify} />}
        {route === 'instructions' && <InstructionsPage notify={notify} />}
        {route === 'preferences' && <PreferencesPage notify={notify} />}
        {route === 'insights' && <InsightsPage notify={notify} />}
        {route === 'settings' && <SettingsPage health={health} setHealth={setHealth} notify={notify} />}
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

function Logo() {
  return (
    <div className="logo" aria-label="Cocoon">
      <div className="logo-mark"><Eye size={21} strokeWidth={2.4} /></div>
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
      <Icon size={compact ? 21 : 19} strokeWidth={active ? 2.5 : 2} />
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
        {health?.fixture ? '演示数据' : providerState === 'paused' ? '采集已暂停' : providerState === 'disabled' ? '仅本地候选' : '仅在本机处理'}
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
          <h2>这一轮，先看这些</h2>
          <p>{run ? `${run.candidates.length} 条候选 · ${run.algorithmVersion}` : '正在准备候选'}</p>
        </div>
        <div className="toolbar-actions">
          <div className="segmented" aria-label="排序模式">
            {([['auto', '自动'], ['shadow', '原序'], ['interleave', '对比'], ['rerank', '重排']] as const).map(([value, label]) => (
              <button key={value} className={cn(mode === value && 'active')} onClick={() => { setMode(value); void load(false) }} disabled={loading}>{label}</button>
            ))}
          </div>
          <button className="icon-button" onClick={() => setShowImport((value) => !value)} title="批量导入候选"><Import size={18} /></button>
          <button className="icon-button" onClick={() => void load(false)} title="换一批" disabled={loading}>
            <RefreshCw size={18} className={loading ? 'spin' : ''} />
          </button>
        </div>
      </section>

      {showImport && (
        <div className="soft-banner" style={{ flexDirection: 'column', alignItems: 'stretch', gap: '0.5rem' }}>
          <textarea
            value={importText}
            onChange={(event) => setImportText(event.target.value)}
            placeholder={'粘贴 BVID 或视频链接，每行一条\nBV1xx411c7mD\nhttps://www.bilibili.com/video/BV...'}
            rows={3}
            style={{ width: '100%', resize: 'vertical', borderRadius: '0.5rem', padding: '0.5rem', border: '1px solid var(--border)', background: 'var(--card)', color: 'inherit', fontFamily: 'inherit', fontSize: '0.85rem' }}
          />
          <div style={{ display: 'flex', gap: '0.5rem', justifyContent: 'flex-end' }}>
            <button className="ghost-button" onClick={() => { setShowImport(false); setImportText('') }}>取消</button>
            <button className="primary-button" disabled={!importText.trim()} onClick={() => {
              void api.importCandidates(importText.trim()).then((result) => {
                notify(result.message, result.imported > 0 ? 'success' : 'info')
                if (result.imported > 0) { setImportText(''); setShowImport(false); void load(false) }
              }).catch((error) => notify(humanError(error), 'error'))
            }}>导入</button>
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

      {run && run.candidates.length > 0 && page < 2 && (
        <button className="load-more" onClick={() => void load(true)} disabled={loading}>
          {loading ? <LoaderCircle className="spin" size={18} /> : <Plus size={18} />}
          {loading ? '正在补充候选' : '再看一页'}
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

function FeedFilterSummary({ status, mode, candidateCount }: { status?: FeedFilterStatus; mode: string; candidateCount: number }) {
  const state = status?.state || 'not_applied'
  const applied = state === 'applied'
  const observing = state === 'shadow_observed_only'
  const allFiltered = state === 'all_filtered'
  const semanticDegraded = status?.semanticState === 'unavailable' || status?.semanticState === 'partial'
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
      if (visible.current && !document.hidden && startedAt.current === null) startedAt.current = performance.now()
    }
    const observer = new IntersectionObserver(([entry]) => {
      visible.current = entry.intersectionRatio >= 0.5
      if (visible.current) resume()
      else pause()
    }, { threshold: [0, 0.5, 1] })
    observer.observe(element)
    const onVisibility = () => document.hidden ? pause() : resume()
    document.addEventListener('visibilitychange', onVisibility)
    const timer = window.setInterval(() => {
      const total = accumulated.current + (startedAt.current === null ? 0 : performance.now() - startedAt.current)
      if (total >= 1_000 && !sentValid.current) {
        sentValid.current = true
        enqueueEvent(impressionId, 'IMPRESSION', { visible_ratio: 0.5, visible_ms: Math.round(total), run_id: runId })
      }
      if (total >= 2_000 && !sentSerious.current) {
        sentSerious.current = true
        enqueueEvent(impressionId, 'SERIOUS_IMPRESSION', { visible_ratio: 0.5, visible_ms: Math.round(total), run_id: runId })
      }
    }, 200)
    return () => {
      pause()
      observer.disconnect()
      document.removeEventListener('visibilitychange', onVisibility)
      window.clearInterval(timer)
    }
  }, [enabled, impressionId, runId])

  return ref
}

function VideoCard({ candidate, runId, fixture, notify }: { candidate: FeedCandidate; runId: string; fixture: boolean; notify: (text: string, tone?: 'success' | 'error' | 'info') => void }) {
  const ref = useImpression(candidate.impressionId, runId, !fixture)
  const [feedback, setFeedback] = useState<string | null>(null)
  const [clicked, setClicked] = useState(false)
  const [watchReport, setWatchReport] = useState<string | null>(null)
  const [autoEstimate, setAutoEstimate] = useState<number | null>(null)
  const [imgFailed, setImgFailed] = useState(false)
  const [interactionOpen, setInteractionOpen] = useState(false)
  const [confirmedInteractions, setConfirmedInteractions] = useState<VerifiedInteractionType[]>(candidate.activeInteractions)
  const [draftInteractions, setDraftInteractions] = useState<VerifiedInteractionType[]>(candidate.activeInteractions)
  const [interactionNote, setInteractionNote] = useState('')
  const pendingInteractionEvents = useRef(new Map<string, { type: VerifiedInteractionType; delta: 1 | -1 }>())
  const colorClass = `thumb-tone-${(candidate.position % 6) + 1}`

  useEffect(() => {
    const onEstimated = (event: Event) => {
      const detail = (event as CustomEvent<{ impressionId: string; watchSeconds: number }>).detail
      if (!detail || detail.impressionId !== candidate.impressionId) return
      setAutoEstimate(detail.watchSeconds)
      notify(`已按离开时长估记观看约 ${formatDuration(detail.watchSeconds)}，不准可在卡片上修正`, 'info')
    }
    window.addEventListener('cocoon:watch-estimated', onEstimated)
    return () => window.removeEventListener('cocoon:watch-estimated', onEstimated)
  }, [candidate.impressionId, notify])

  useEffect(() => {
    setConfirmedInteractions(candidate.activeInteractions)
    setDraftInteractions(candidate.activeInteractions)
  }, [candidate.bvid, candidate.activeInteractions.join('|')])

  useEffect(() => {
    const onSyncResult = (event: Event) => {
      const detail = (event as CustomEvent<EventSyncResult>).detail
      if (!detail?.attemptedIds?.length) return
      const errors = new Map(detail.errors.map((item) => [item.event_id, item]))
      const rejected: Array<{ type: VerifiedInteractionType; delta: 1 | -1 }> = []
      for (const id of detail.attemptedIds) {
        const pending = pendingInteractionEvents.current.get(id)
        if (!pending) continue
        const error = errors.get(id)
        if (error?.retryable !== false && error) continue
        pendingInteractionEvents.current.delete(id)
        if (error?.retryable === false) rejected.push(pending)
      }
      if (!rejected.length) return
      const rollback = (current: VerifiedInteractionType[]) => {
        const next = new Set(current)
        rejected.forEach(({ type, delta }) => delta === 1 ? next.delete(type) : next.add(type))
        return [...next]
      }
      setConfirmedInteractions(rollback)
      setDraftInteractions(rollback)
      notify(`有 ${rejected.length} 条互动记录未通过校验，界面已回滚`, 'error')
    }
    window.addEventListener('cocoon:event-sync-result', onSyncResult)
    return () => window.removeEventListener('cocoon:event-sync-result', onSyncResult)
  }, [notify])

  const recordFeedback = (type: 'LIKE' | 'LESS' | 'DISLIKE', label: string) => {
    setFeedback(type)
    if (!fixture) enqueueEvent(candidate.impressionId, type, {
      run_id: runId,
      bvid: candidate.bvid,
      position: candidate.position,
      source: 'local_ui',
      signal_kind: 'recommendation_feedback',
    })
    notify(fixture ? '这是演示反馈，不会写入真实偏好' : `${label}，这会作为${type === 'LIKE' ? '较强正向' : '负向'}证据`, fixture ? 'info' : 'success')
  }

  const recordClick = () => {
    setClicked(true)
    if (!fixture) {
      enqueueEvent(candidate.impressionId, 'CLICK', { run_id: runId, bvid: candidate.bvid, position: candidate.position })
      armWatchEstimate({
        impressionId: candidate.impressionId,
        bvid: candidate.bvid,
        runId,
        position: candidate.position,
        duration: candidate.duration,
      })
    }
  }

  // 自报观看结果走已有的 WATCH 事件通道，让满意度信号不依赖实验性 B 站历史同步。
  const recordWatch = (report: 'finished' | 'half' | 'skipped', fraction: number, label: string) => {
    disarmWatchEstimate(candidate.impressionId)
    setWatchReport(report)
    if (!fixture) {
      enqueueEvent(candidate.impressionId, 'WATCH', {
        watch_seconds: Math.round(candidate.duration * fraction),
        duration: candidate.duration,
        run_id: runId,
        bvid: candidate.bvid,
        position: candidate.position,
        self_report: report,
      })
    }
    notify(fixture ? '这是演示反馈，不会写入真实偏好' : `${label}，已计入满意度信号`, fixture ? 'info' : 'success')
  }

  const openInteractionRecorder = () => {
    setDraftInteractions(confirmedInteractions)
    setInteractionOpen(true)
  }

  const toggleInteraction = (type: VerifiedInteractionType) => {
    setDraftInteractions((current) => {
      const next = new Set(current)
      if (next.has(type)) {
        next.delete(type)
      } else {
        // “三连”已经包含点赞、投币和收藏，避免同一事实被重复计权。
        if (type === 'TRIPLE') {
          next.delete('LIKE')
          next.delete('COIN')
          next.delete('FAVORITE')
        } else if (type === 'LIKE' || type === 'COIN' || type === 'FAVORITE') {
          next.delete('TRIPLE')
        }
        next.add(type)
      }
      return [...next]
    })
  }

  const confirmInteractions = () => {
    const added = draftInteractions.filter((type) => !confirmedInteractions.includes(type))
    const removed = confirmedInteractions.filter((type) => !draftInteractions.includes(type))
    if (!added.length && !removed.length) {
      setInteractionOpen(false)
      return
    }
    const record = (type: VerifiedInteractionType, delta: 1 | -1) => {
      const target = type === 'FOLLOW' ? `up:${candidate.upMid || candidate.upName}` : `video:${candidate.bvid}`
      if (!fixture) {
        const id = enqueueEvent(candidate.impressionId, type, {
        delta,
        verified: true,
        verification: 'user_confirmed',
        source: 'bilibili',
        target,
        dedupe_key: `bilibili:${target}:${type.toLowerCase()}`,
        run_id: runId,
        bvid: candidate.bvid,
        up_mid: candidate.upMid,
        position: candidate.position,
        recorded_via: 'cocoon_card',
        ...(type === 'VOTE' && interactionNote.trim() ? { interaction_note: interactionNote.trim().slice(0, 120) } : {}),
        })
        if (id) pendingInteractionEvents.current.set(id, { type, delta })
      }
    }
    added.forEach((type) => record(type, 1))
    removed.forEach((type) => record(type, -1))
    if (!fixture) void flushEvents()
    setConfirmedInteractions(draftInteractions)
    setInteractionOpen(false)
    const summary = [
      added.length ? `记录 ${added.map(interactionLabel).join('、')}` : '',
      removed.length ? `撤销 ${removed.map(interactionLabel).join('、')}` : '',
    ].filter(Boolean).join('；')
    notify(fixture ? `演示：已${summary}，不会写入真实偏好` : `已${summary}，仅作为你确认的互动事实`, fixture ? 'info' : 'success')
  }

  return (
    <article className="video-card" ref={ref as React.RefObject<HTMLElement>} data-impression-id={candidate.impressionId}>
      <a
        className={cn('video-thumb', colorClass)}
        href={candidate.url}
        target="_blank"
        rel="noreferrer"
        onClick={recordClick}
        aria-label={`在哔哩哔哩打开：${candidate.title}`}
      >
        {candidate.coverUrl && !imgFailed ? <img src={candidate.coverUrl} alt="" loading="lazy" referrerPolicy="no-referrer" onError={() => setImgFailed(true)} /> : (
          <div className="thumb-fallback"><Play size={28} fill="currentColor" /><span>{candidate.category || '为你推荐'}</span></div>
        )}
        <span className="duration">{formatDuration(candidate.duration)}</span>
        <span className="open-chip"><ExternalLink size={13} /> B站打开</span>
      </a>
      <div className="video-body">
        <div className="source-row">
          <span className={cn('source-chip', candidate.source === '探索位' && 'explore', candidate.source === '首页筛选' && 'filtered')}><Sparkles size={12} />{candidate.source}</span>
          <span className="position">{candidate.officialPosition && candidate.officialPosition !== candidate.position ? `首页 #${candidate.officialPosition} → #${candidate.position}` : `#${candidate.position}`}</span>
        </div>
        <a className="video-title" href={candidate.url} target="_blank" rel="noreferrer" onClick={recordClick}>
          {candidate.title}
        </a>
        <div className="up-row"><UserRound size={14} /><span>{candidate.upName}</span>{candidate.category && <><span className="dot-separator">·</span><span>{candidate.category}</span></>}</div>
        <div className="reason"><Lightbulb size={14} /><span>{candidate.reason}</span></div>
        <div className="card-actions" aria-label="本地反馈">
          <button disabled={feedback === 'LIKE'} className={feedback === 'LIKE' ? 'selected' : ''} onClick={() => recordFeedback('LIKE', '已记住你想多看此类')}><Heart size={16} fill={feedback === 'LIKE' ? 'currentColor' : 'none'} />多推此类</button>
          <button disabled={feedback === 'LESS'} className={feedback === 'LESS' ? 'selected' : ''} onClick={() => recordFeedback('LESS', '会少推荐一些相似内容')}><EyeOff size={16} />少推</button>
          <button disabled={feedback === 'DISLIKE'} className={feedback === 'DISLIKE' ? 'selected danger' : ''} onClick={() => recordFeedback('DISLIKE', '已标记不感兴趣')}><ThumbsDown size={16} />不感兴趣</button>
          <button className={cn(confirmedInteractions.length > 0 && 'selected verified')} onClick={openInteractionRecorder}><BadgeCheck size={16} />{confirmedInteractions.length ? `已互动 ${confirmedInteractions.length}` : '已互动'}</button>
        </div>
        {confirmedInteractions.length > 0 && !interactionOpen && (
          <button className="confirmed-interactions" onClick={openInteractionRecorder} aria-label="修改或撤销已确认的互动">
            <BadgeCheck size={14} />
            <span>已确认发生：{confirmedInteractions.map(interactionLabel).join('、')}</span>
            <em>修改 / 撤销</em>
          </button>
        )}
        {interactionOpen && (
          <div className="interaction-recorder" aria-label="记录已发生的 B 站互动">
            <div className="interaction-heading">
              <div><strong>哪些互动已经发生？</strong><span>仅记录你确认的事实，不会替你向 B 站操作</span></div>
              <button className="close-button" onClick={() => setInteractionOpen(false)} aria-label="关闭互动记录"><X size={15} /></button>
            </div>
            <div className="interaction-options">
              {interactionOptions.map((option) => {
                const Icon = option.icon
                const selected = draftInteractions.includes(option.type)
                return <button type="button" key={option.type} className={selected ? 'selected' : ''} aria-pressed={selected} title={option.detail} onClick={() => toggleInteraction(option.type)}><Icon size={15} />{option.label}<Check size={13} className="interaction-check" /></button>
              })}
            </div>
            {draftInteractions.includes('VOTE') && <input className="interaction-note" value={interactionNote} maxLength={120} onChange={(event) => setInteractionNote(event.target.value)} placeholder="可选：投票主题或选项（不填也可以）" aria-label="投票说明" />}
            <div className="interaction-footer">
              <span><ShieldCheck size={14} />评论只记“已发生”，不读取内容</span>
              <div>
                <button className="text-button" onClick={() => { setDraftInteractions(confirmedInteractions); setInteractionOpen(false) }}>取消</button>
                <button className="primary-small" disabled={draftInteractions.length === 0 && confirmedInteractions.length === 0} onClick={confirmInteractions}><BadgeCheck size={14} />{draftInteractions.length ? '确认已发生' : confirmedInteractions.length ? '确认撤销记录' : '选择后确认'}</button>
              </div>
            </div>
          </div>
        )}
        {clicked && candidate.duration > 0 && (
          <div className="card-actions watch-report" aria-label="观看自报">
            <span className="watch-report-label">
              {watchReport !== null
                ? '已记录'
                : autoEstimate === null
                  ? '看得怎么样？'
                  : autoEstimate >= candidate.duration
                    ? '已估记 看完？'
                    : `已估记 ${formatDuration(autoEstimate)}`}
            </span>
            <button disabled={watchReport !== null} className={watchReport === 'finished' ? 'selected' : ''} onClick={() => recordWatch('finished', 1, '看完了')}><Check size={16} />看完了</button>
            <button disabled={watchReport !== null} className={watchReport === 'half' ? 'selected' : ''} onClick={() => recordWatch('half', 0.5, '看了一半')}><Clock3 size={16} />看了一半</button>
            <button disabled={watchReport !== null} className={watchReport === 'skipped' ? 'selected danger' : ''} onClick={() => recordWatch('skipped', 0.05, '几乎没看')}><X size={16} />没怎么看</button>
          </div>
        )}
      </div>
    </article>
  )
}

function InstructionComposer({ compact = false, onApplied, notify }: {
  compact?: boolean
  onApplied?: () => void
  notify: (text: string, tone?: 'success' | 'error' | 'info') => void
}) {
  // 推荐页快捷框的语境是"这一轮想看什么"，默认仅下一轮；
  // 管理页默认长期（仍需确认）。写了"以后/长期/总是"等词时两处都判为长期。
  const defaultLifecycle = compact ? 'next_run' as const : 'persistent' as const
  const [text, setText] = useState('')
  const [parsed, setParsed] = useState<ParsedInstruction | null>(null)
  const [busy, setBusy] = useState(false)
  const [applied, setApplied] = useState(false)

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    if (!text.trim() || busy) return
    setBusy(true)
    setApplied(false)
    try {
      const result = await api.parseInstruction(text.trim(), defaultLifecycle)
      setParsed(result)
      if (!result.requiresConfirmation && result.parseConfidence >= 0.9) {
        await api.confirmInstruction(result.parseId, result.actions)
        setApplied(true)
        notify('已理解，会在下一轮推荐中生效')
        onApplied?.()
      }
    } catch (error) {
      notify(humanError(error), 'error')
    } finally {
      setBusy(false)
    }
  }

  const confirm = async () => {
    if (!parsed) return
    setBusy(true)
    try {
      await api.confirmInstruction(parsed.parseId, parsed.actions)
      setApplied(true)
      notify('偏好已确认并写入时间线')
      onApplied?.()
    } catch (error) {
      notify(humanError(error), 'error')
    } finally { setBusy(false) }
  }

  const undo = async () => {
    if (!parsed) return
    setBusy(true)
    try {
      await api.undoInstruction(parsed.parseId)
      setParsed(null)
      setApplied(false)
      notify('已撤销这次指令', 'info')
    } catch (error) { notify(humanError(error), 'error') } finally { setBusy(false) }
  }

  return (
    <section className={cn('instruction-composer', compact && 'compact')}>
      <div className="composer-heading">
        <div className="spark-icon"><Sparkles size={20} /></div>
        <div><strong>{compact ? '现在想看点什么？' : '直接用自己的话告诉我'}</strong><span>{compact ? '一句话会影响下一轮，但不会偷偷改成永久规则' : '例如题材、节奏、UP 风格、时长，或者只针对今天'}</span></div>
      </div>
      <form onSubmit={submit} className="composer-form">
        <input value={text} onChange={(event) => setText(event.target.value)} placeholder="比如：这次来点轻松的 MC，不要太肝" aria-label="推荐偏好指令" />
        <button type="submit" disabled={!text.trim() || busy}>{busy ? <LoaderCircle className="spin" size={18} /> : <Send size={18} />}<span>{compact ? '告诉我' : '理解这句话'}</span></button>
      </form>
      {parsed && (
        <div className={cn('parse-card', applied && 'applied')}>
          <div className="parse-top">
            <div>
              <span className="confidence-label">
                解析把握 {pct(parsed.parseConfidence)}
                {parsed.parser && <em className={cn('parser-badge', parsed.parser === 'fallback' && 'local')}>{parsed.parser === 'fallback' ? '本地规则' : 'DeepSeek'}</em>}
              </span>
              <strong>{parsed.clarification || parsed.actions.map((item) => item.summary).join('；')}</strong>
            </div>
            <button className="close-button" onClick={() => setParsed(null)} aria-label="关闭"><X size={17} /></button>
          </div>
          <div className="parse-actions">
            {parsed.actions.map((action) => (
              <span key={action.actionId} className={cn('action-chip', action.direction)}>{action.direction === 'negative' ? '减少' : '增加'} · {action.target}<small>{action.lifecycle === 'next_feed' ? '仅下一轮' : '长期偏好'}</small></span>
            ))}
          </div>
          <div className="parse-footer">
            <span>{applied
              ? <><Check size={15} /> 已生效</>
              : parsed.parseConfidence < 0.7
                ? '请在上方补充答案后重新理解；这份低把握结果不会直接生效'
                : parsed.requiresConfirmation ? '这是长期或较强改动，需要你确认' : '高把握临时指令，可直接应用'}</span>
            <div>
              {applied ? <button className="text-button" onClick={() => void undo()} disabled={busy}><Undo2 size={15} />撤销</button> : (
                parsed.parseConfidence < 0.7
                  ? <button className="primary-small" onClick={() => setParsed(null)} disabled={busy}>补充后重试</button>
                  : <button className="primary-small" onClick={() => void confirm()} disabled={busy}><Check size={15} />确认应用</button>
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
      notify('谢谢，这会帮助分清“题材”和“风格”')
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
        <span className="eyebrow">只问这一次</span>
        <h3>{question.text}</h3>
        {question.context && <p>{question.context}</p>}
        <div className="question-options">
          {question.options.map((option) => <button key={option.id} onClick={() => void answer(option.id)} disabled={busy}><strong>{option.label}</strong>{option.detail && <span>{option.detail}</span>}</button>)}
        </div>
        <button className="skip-question" onClick={() => void ignore()} disabled={busy}>这次不回答</button>
      </div>
    </aside>
  )
}

function InstructionsPage({ notify }: { notify: (text: string, tone?: 'success' | 'error' | 'info') => void }) {
  const examples = ['今天只想看轻松短视频', '少一点工业 MC，我不喜欢太肝的', '多推荐这个 UP 的叙事风格', '最近想系统看完长篇科普']
  return (
    <div className="page-stack narrow-page">
      <InstructionComposer notify={notify} />
      <section className="panel">
        <div className="section-title"><div><h2>怎么说都可以</h2><p>生命周期会先由规则判断，模型只负责拆成最多三个清晰动作。</p></div><BookOpen size={21} /></div>
        <div className="example-grid">
          {examples.map((example, index) => <div className="example-card" key={example}><span>0{index + 1}</span><p>“{example}”</p><small>{index === 0 ? '只影响下一轮' : index === 1 ? '长期负偏好，需确认' : index === 2 ? 'UP 风格正偏好' : '长期主题偏好'}</small></div>)}
        </div>
      </section>
      <section className="panel privacy-note">
        <ShieldCheck size={22} />
        <div><strong>指令不会把你的身份一起发给模型</strong><p>启用云端解析时，只发送这句话和最多 50 条相关行为摘要；Cookie、UID、密钥不会离开本机。你可以在设置中完全关闭云端。</p></div>
      </section>
    </div>
  )
}

function PreferencesPage({ notify }: { notify: (text: string, tone?: 'success' | 'error' | 'info') => void }) {
  const [data, setData] = useState<PreferenceCollection | null>(null)
  const [filter, setFilter] = useState<'all' | 'active' | 'sleeping'>('all')
  const [rollback, setRollback] = useState<RollbackPreview | null>(null)
  const [rollbackOpen, setRollbackOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [rollbackTarget, setRollbackTarget] = useState(() => {
    const date = new Date(Date.now() - 7 * 24 * 3_600_000)
    const local = new Date(date.getTime() - date.getTimezoneOffset() * 60_000)
    return local.toISOString().slice(0, 16)
  })

  const load = useCallback(() => api.getPreferences().then(setData).catch((error) => notify(humanError(error), 'error')), [notify])
  useEffect(() => { void load() }, [load])

  const visible = data?.items.filter((item) => filter === 'all' || (filter === 'active' ? item.status === 'active' || item.status === 'weak' : item.status === 'sleeping')) || []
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
      notify('已追加补偿事件，观看与曝光事实保持不变')
      void load()
    } catch (error) { notify(humanError(error), 'error') } finally { setBusy(false) }
  }

  return (
    <div className="page-stack">
      <section className="governance-summary">
        <div><span className="summary-icon pink"><SlidersHorizontal /></span><strong>{data?.items.filter((item) => item.status === 'active').length ?? '—'}</strong><small>正在影响排序</small></div>
        <div><span className="summary-icon blue"><EyeOff /></span><strong>{data?.items.filter((item) => item.status === 'sleeping').length ?? '—'}</strong><small>休眠观察</small></div>
        <div><span className="summary-icon amber"><History /></span><strong>{data?.items.reduce((sum, item) => sum + item.events.length, 0) ?? '—'}</strong><small>可追溯事件</small></div>
        <div className="rollback-controls">
          <label><span>回到任意时刻</span><input type="datetime-local" value={rollbackTarget} max={new Date(Date.now() - new Date().getTimezoneOffset() * 60_000).toISOString().slice(0, 16)} onChange={(event) => setRollbackTarget(event.target.value)} /></label>
          <button className="rollback-button" onClick={() => void previewRollback()} disabled={busy || !rollbackTarget}><RotateCcw size={18} />预览差异</button>
        </div>
      </section>

      <div className="filter-row">
        <div className="segmented small">
          {([['all', '全部'], ['active', '生效中'], ['sleeping', '休眠']] as const).map(([value, label]) => <button key={value} className={filter === value ? 'active' : ''} onClick={() => setFilter(value)}>{label}</button>)}
        </div>
        <span>投影更新于 {formatTime(data?.projectedAt)}</span>
      </div>

      {!data ? <PreferenceSkeleton /> : visible.length ? <div className="preference-list">{visible.map((preference) => <PreferenceCard preference={preference} key={preference.id} />)}</div> : <EmptyState icon={<Search />} title="这里还没有偏好" detail="试着在指令页说一句你想增加或减少的内容。" />}

      {rollbackOpen && rollback && (
        <div className="drawer-backdrop" onMouseDown={(event) => { if (event.currentTarget === event.target) setRollbackOpen(false) }}>
          <section className="rollback-drawer" role="dialog" aria-modal="true" aria-label="回档预览">
            <div className="drawer-handle" />
            <div className="drawer-title"><div><span className="eyebrow">回档预览</span><h2>将偏好状态回到 {formatTime(rollback.targetAt)}</h2></div><button className="close-button" onClick={() => setRollbackOpen(false)}><X /></button></div>
            <div className="rollback-fact"><ShieldCheck size={20} /><p>只追加补偿性事件，不删除任何历史，也不会改动已经发生的曝光和观看。</p></div>
            <div className="change-list">{rollback.changes.map((change) => <div className="change-row" key={`${change.preferenceId}-${change.label}`}><strong>{change.label}</strong><span><del>{change.from}</del><ChevronRight size={15} />{change.to}</span></div>)}</div>
            <div className="drawer-footer"><button className="secondary-button" onClick={() => setRollbackOpen(false)}>先不回档</button><button className="danger-button" onClick={() => void applyRollback()} disabled={busy}>{busy ? <LoaderCircle className="spin" /> : <RotateCcw />}确认追加 {rollback.eventCount} 个补偿事件</button></div>
          </section>
        </div>
      )}
    </div>
  )
}

function PreferenceCard({ preference }: { preference: Preference }) {
  const [expanded, setExpanded] = useState(false)
  const confidenceTone = preference.confidence >= 0.75 ? 'strong' : preference.confidence >= 0.55 ? 'weak' : 'sleeping'
  const direction = preference.direction === 'negative' ? '减少' : '增加'
  return (
    <article className={cn('preference-card', preference.status === 'sleeping' && 'is-sleeping')}>
      <button className="preference-main" onClick={() => setExpanded((value) => !value)} aria-expanded={expanded}>
        <div className={cn('direction-mark', preference.direction)}>{preference.direction === 'negative' ? '−' : '+'}</div>
        <div className="preference-copy">
          <div className="preference-heading"><h3>{preference.label}</h3><span className={cn('state-chip', confidenceTone)}>{preference.status === 'sleeping' ? '休眠' : preference.status === 'weak' ? '弱影响' : '生效中'}</span></div>
          <p>{direction} · {preference.source} · {preference.effect || '按置信度影响排序'}</p>
          <div className="confidence-row"><div className="confidence-track"><span style={{ width: `${Math.min(100, preference.confidence * 100)}%` }} /></div><strong>{pct(preference.confidence)}</strong><small>置信度</small></div>
        </div>
        <div className="preference-stats"><div><strong>{preference.weight > 0 ? '+' : ''}{preference.weight.toFixed(2)}</strong><span>权重</span></div><div><strong>{preference.evidenceCount}</strong><span>证据</span></div></div>
        <ChevronDown className={expanded ? 'rotated' : ''} size={20} />
      </button>
      {expanded && (
        <div className="preference-detail">
          <div className="beta-panel"><div><span>独立置信后验</span><strong>Beta({preference.alpha.toFixed(1)}, {preference.beta.toFixed(1)})</strong></div><p>解析把握与这项置信度相互独立；这里只反映行为证据是否持续支持这条偏好。</p></div>
          <div className="timeline">
            {preference.events.map((event) => <div className="timeline-item" key={event.id}><span className="timeline-dot" /><div><strong>{event.type.replaceAll('_', ' ')}</strong><p>{event.summary}</p><small>{formatTime(event.createdAt)}{event.alpha !== undefined ? ` · Beta(${event.alpha.toFixed(1)}, ${event.beta?.toFixed(1)})` : ''}</small></div></div>)}
          </div>
        </div>
      )}
    </article>
  )
}

function PreferenceSkeleton() {
  return <div className="preference-list">{Array.from({ length: 3 }).map((_, i) => <div className="preference-card skeleton-pref" key={i}><div className="skeleton line wide" /><div className="skeleton line" /></div>)}</div>
}

function InsightsPage({ notify }: { notify: (text: string, tone?: 'success' | 'error' | 'info') => void }) {
  const [metrics, setMetrics] = useState<Metrics | null>(null)
  const [phaseBusy, setPhaseBusy] = useState(false)
  useEffect(() => { void api.getMetrics().then(setMetrics) }, [])
  if (!metrics) return <div className="page-stack"><InsightsSkeleton /></div>
  const maxImpressions = Math.max(...metrics.daily.map((day) => day.impressions), 1)
  const shadowReady = metrics.activeDays >= 5 && metrics.validImpressions >= 300 && metrics.attributedWatches >= 30
  const rerankReady = (metrics.relativeLift ?? 0) >= 0.05 && (metrics.winProbability ?? 0) >= 0.95 && (metrics.coverageDelta ?? 0) >= -0.1
  return (
    <div className="page-stack">
      <section className="metric-grid">
        <MetricCard icon={<Gauge />} tone="pink" label="平均满意度" value={pct(metrics.averageReward)} detail="观看时长 × 完播比例" />
        <MetricCard icon={<Eye />} tone="blue" label="有效曝光" value={metrics.validImpressions.toLocaleString()} detail={`${metrics.activeDays} 个活跃日`} />
        <MetricCard icon={<Play />} tone="green" label="可归因观看" value={metrics.attributedWatches.toLocaleString()} detail="历史仅作弱标签" />
        <MetricCard icon={<TrendingUp />} tone="amber" label="相对提升" value={metrics.relativeLift === undefined ? '观察中' : `${metrics.relativeLift >= 0 ? '+' : ''}${pct(metrics.relativeLift, 1)}`} detail={`胜出概率 ${pct(metrics.winProbability)}`} />
      </section>

      <div className="insight-grid">
        <section className="panel chart-panel">
          <div className="section-title"><div><h2>近 7 日满意度</h2><p>柱高为有效曝光，折线点为平均 reward</p></div><span className="legend"><i />满意度</span></div>
          <div className="reward-chart">
            {metrics.daily.map((day) => <div className="chart-column" key={day.date}><div className="bar-space"><span className="impression-bar" style={{ height: `${Math.max(12, day.impressions / maxImpressions * 100)}%` }} /><i className="reward-point" style={{ bottom: `${day.reward * 100}%` }} title={`满意度 ${pct(day.reward)}`} /></div><strong>{pct(day.reward)}</strong><small>{day.date}</small></div>)}
          </div>
        </section>
        <section className="panel reason-panel">
          <div className="section-title"><div><h2>为什么点开</h2><p>最近归因行为的解释构成</p></div><Lightbulb size={20} /></div>
          <div className="reason-bars">{metrics.reasons.map((reason) => <div key={reason.label}><div><span>{reason.label}</span><strong>{reason.value}%</strong></div><div className="reason-track"><span style={{ width: `${reason.value}%` }} /></div></div>)}</div>
        </section>
      </div>

      <section className="panel phase-panel">
        <div className="section-title"><div><h2>发布阶段</h2><p>只有数据量和安全指标都过线，下一阶段才会解锁。</p></div><span className="phase-badge">当前：{metrics.phaseLabel || metrics.phase}</span></div>
        <div className="phase-steps">
          <PhaseStep number="01" title="原序影子观察" active={metrics.phase === 'shadow'} complete={shadowReady} detail={`${metrics.activeDays}/5 天 · ${metrics.validImpressions}/300 曝光 · ${metrics.attributedWatches}/30 观看`} />
          <PhaseStep number="02" title="同候选对比实验" active={metrics.phase === 'interleave'} complete={metrics.phase === 'rerank'} detail="至少 14 个活跃日与 200 个有效归因" />
          <PhaseStep number="03" title="默认智能重排" active={metrics.phase === 'rerank'} complete={rerankReady} detail={`提升 ${pct(metrics.relativeLift)} · 胜出概率 ${pct(metrics.winProbability)} · 覆盖变化 ${pct(metrics.coverageDelta)}`} />
        </div>
        {metrics.phase !== 'rerank' && (
          <div style={{ marginTop: '0.75rem', display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
            <button className="ghost-button" disabled={phaseBusy} onClick={() => {
              setPhaseBusy(true)
              void api.setPhaseOverride('mine').then((result) => {
                notify(`已手动切换到${result.effective_phase === 'mine' ? '智能重排' : result.effective_phase}模式`, 'success')
                void api.getMetrics().then(setMetrics)
              }).catch((error) => notify(humanError(error), 'error')).finally(() => setPhaseBusy(false))
            }}>数据还不够，但我想先试试智能重排</button>
            <button className="ghost-button" disabled={phaseBusy} onClick={() => {
              setPhaseBusy(true)
              void api.setPhaseOverride(null).then(() => {
                notify('已恢复自动阶段判定', 'info')
                void api.getMetrics().then(setMetrics)
              }).catch((error) => notify(humanError(error), 'error')).finally(() => setPhaseBusy(false))
            }}>恢复自动</button>
          </div>
        )}
      </section>
    </div>
  )
}

function MetricCard({ icon, tone, label, value, detail }: { icon: ReactNode; tone: string; label: string; value: string; detail: string }) {
  return <div className="metric-card"><span className={cn('metric-icon', tone)}>{icon}</span><div><span>{label}</span><strong>{value}</strong><small>{detail}</small></div></div>
}

function PhaseStep({ number, title, active, complete, detail }: { number: string; title: string; active: boolean; complete: boolean; detail: string }) {
  return <div className={cn('phase-step', active && 'active', complete && 'complete')}><span className="phase-number">{complete ? <Check size={18} /> : number}</span><div><strong>{title}</strong><p>{detail}</p></div><span className="phase-status">{complete ? '已达标' : active ? '进行中' : '待解锁'}</span></div>
}

function InsightsSkeleton() {
  return <><div className="metric-grid">{Array.from({ length: 4 }).map((_, i) => <div className="metric-card skeleton-pref" key={i}><div className="skeleton line wide" /><div className="skeleton line" /></div>)}</div><div className="panel skeleton-chart skeleton" /></>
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
      setHealth(await api.getHealth())
      notify(`${provider === 'deepseek' ? 'DeepSeek' : 'Kimi'} 已${nextEnabled ? '启用' : '关闭'}`)
    } catch (error) {
      notify(humanError(error), 'error')
    } finally {
      setCloudBusy(null)
    }
  }

  const probeProvider = async () => {
    setProbeBusy(true)
    try {
      const result = await api.probeProvider()
      setHealth(await api.getHealth())
      notify(`契约探测通过，收到 ${result.candidate_count} 条候选`)
    } catch (error) {
      notify(humanError(error), 'error')
    } finally {
      setProbeBusy(false)
    }
  }

  const providerState = health?.provider?.state || 'offline'
  return (
    <div className="page-stack settings-grid">
      <section className="panel system-card wide">
        <div className="section-title"><div><h2>系统健康</h2><p>所有核心事实与凭据都留在这台电脑上。</p></div><button className="icon-button" onClick={() => void refreshHealth()}><RefreshCw size={17} /></button></div>
        <div className="health-grid">
          <HealthItem icon={<Activity />} label="本地 API" state={health?.overall || 'offline'} detail={health?.version || '等待连接'} />
          <HealthItem icon={<ShieldCheck />} label="候选采集" state={providerState} detail={providerState === 'paused' ? `暂停至 ${formatTime(health?.provider?.pausedUntil)}` : `${health?.provider?.riskCount7d ?? 0}/3 次风险响应`} />
          <HealthItem icon={<Zap />} label="本地数据库" state={health?.database?.state || 'unknown'} detail={health?.database?.detail || 'SQLite WAL'} />
          <HealthItem icon={<History />} label="最近备份" state={health?.database?.lastBackupAt ? 'healthy' : 'unknown'} detail={formatTime(health?.database?.lastBackupAt)} />
        </div>
        {(providerState === 'paused' || providerState === 'disabled') && <div className="inline-risk"><CircleAlert size={18} /><span>{health?.provider?.reason || '风险熔断已生效，不会自动重试或绕过验证。'} 当前可以继续使用缓存和手动候选。</span></div>}
        {providerState === 'probe_required' && <div className="inline-risk"><CircleAlert size={18} /><span>实验读取已配置，但真实接口尚未放行。探测只请求一次；失败后会按规则暂停。</span><button className="primary-small" onClick={() => void probeProvider()} disabled={probeBusy}>{probeBusy ? <LoaderCircle className="spin" /> : <ShieldCheck />}人工探测</button></div>}
      </section>

      <section className="panel manual-card">
        <div className="section-title"><div><h2>手动加入视频</h2><p>适配器不可用时也能继续建立反馈闭环。</p></div><Import size={20} /></div>
        <form className="manual-form" onSubmit={importManual}><input value={manual} onChange={(event) => setManual(event.target.value)} placeholder="粘贴 bilibili.com/video/... 或 BVID" /><button disabled={!manual.trim() || manualBusy}>{manualBusy ? <LoaderCircle className="spin" /> : <Plus />}加入候选</button></form>
        <small className="form-hint">只保存视频标识和必要元数据，不缓存视频内容。</small>
      </section>

      <section className="panel fixture-card">
        <div className="setting-line"><div><strong>演示数据</strong><p>不连接本地服务，用内置样例体验界面。</p></div><button className={cn('toggle', forcedFixture && 'on')} onClick={toggleFixture} role="switch" aria-checked={forcedFixture}><span /></button></div>
      </section>

      <section className="panel cloud-card wide">
        <button className="cloud-heading" onClick={() => setCloudOpen((value) => !value)} aria-expanded={cloudOpen}>
          <div className="cloud-title"><span className="summary-icon violet"><Sparkles /></span><div><h2>云端模型与数据边界</h2><p>{health?.llm?.cloudEnabled ? '已启用，按任务发送最小数据切片' : '当前关闭，不向模型服务发送数据'}</p></div></div>
          <ChevronDown className={cloudOpen ? 'rotated' : ''} />
        </button>
        {cloudOpen && <div className="cloud-detail">
          <div className="model-row"><span>DeepSeek</span><strong>{health?.llm?.deepseek?.model || 'deepseek-v4-flash'}</strong><small>只解析指令、判断语义条件；最多当前候选与 50 条相关行为</small><button className={cn('toggle', health?.llm?.deepseek?.state === 'enabled' && 'on')} role="switch" aria-label="切换 DeepSeek" aria-checked={health?.llm?.deepseek?.state === 'enabled'} disabled={cloudBusy !== null} onClick={() => void toggleCloud('deepseek')}><span /></button></div>
          <div className="model-row"><span>Kimi</span><strong>{health?.llm?.kimi?.model || 'kimi-k2.6'}</strong><small>只润色一次异常提问，不参与排序</small><button className={cn('toggle', health?.llm?.kimi?.state === 'enabled' && 'on')} role="switch" aria-label="切换 Kimi" aria-checked={health?.llm?.kimi?.state === 'enabled'} disabled={cloudBusy !== null} onClick={() => void toggleCloud('kimi')}><span /></button></div>
          <div className="never-cloud"><ShieldCheck /><div><strong>永不上传</strong><p>B 站 Cookie、UID、API 密钥、原始数据库和完整浏览历史。云服务也不能被视为零留存，开启前请阅读 <a href="https://platform.kimi.com/docs/agreement/userprivacy" target="_blank" rel="noreferrer">Kimi 隐私政策</a>与 <a href="https://cdn.deepseek.com/policies/en-US/deepseek-privacy-policy.html" target="_blank" rel="noreferrer">DeepSeek 隐私政策</a>。</p></div></div>
        </div>}
      </section>

      <section className="panel storage-card wide">
        <div className="section-title"><div><h2>存储与备份</h2><p>每天上海时间 03:30 做完整性校验后原子备份。</p></div><History size={20} /></div>
        <div className="storage-row"><div><span>备份位置</span><strong>{health?.backupPath || '（未配置）'}</strong></div><div><span>保留策略</span><strong>30 份日备份 · 12 份月备份</strong></div><div><span>待归因点击</span><strong>{health?.pendingAttribution ?? 0} 条</strong></div></div>
      </section>
    </div>
  )
}

function HealthItem({ icon, label, state, detail }: { icon: ReactNode; label: string; state: string; detail: string }) {
  const good = state === 'healthy' || state === 'ok'
  const warning = state === 'paused' || state === 'degraded' || state === 'unknown'
  return <div className="health-item"><span className={cn('health-item-icon', good && 'good', warning && 'warn')}>{icon}</span><div><strong>{label}</strong><p>{detail}</p></div><span className={cn('mini-state', good && 'good', warning && 'warn')}>{good ? '正常' : state === 'disabled' ? '停用' : state === 'paused' ? '暂停' : '待确认'}</span></div>
}

function EmptyState({ icon, title, detail }: { icon: ReactNode; title: string; detail: string }) {
  return <div className="empty-state"><span>{icon}</span><h3>{title}</h3><p>{detail}</p></div>
}

export default App
