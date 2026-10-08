import type {
  AnomalyQuestion,
  FeedRun,
  Metrics,
  ParsedInstruction,
  PreferenceCollection,
  RollbackPreview,
  SystemHealth,
} from './types'

const now = new Date()
const isoAgo = (hours: number) => new Date(now.getTime() - hours * 3_600_000).toISOString()

const videos = [
  ['BV1mc001', '当我在空岛生存 100 天，最后一棵树决定了一切', '籽岷', 1124, 'Minecraft', ['MC', '生存', '轻量整活'], '你最近看完了 2 条轻松生存'],
  ['BV1cook2', '下班回家 15 分钟，做一碗会发光的葱油拌面', '绵羊料理', 463, '美食', ['料理', '下饭'], '晚饭时段更常看完美食视频'],
  ['BV1tech3', '一张图讲懂大模型是怎么“记住”你的', '老师好我叫何同学', 706, '知识', ['AI', '科普'], '你喜欢节奏清楚的科技科普'],
  ['BV1game4', '不肝不氪，这个独立游戏让我找回探索的快乐', 'STN工作室', 829, '游戏', ['独立游戏', '评测'], '符合“少肝、重探索”偏好'],
  ['BV1music5', '雨天书房｜2 小时安静爵士与翻书声', 'Cafe Music BGM', 7200, '音乐', ['爵士', '学习'], '工作日晚间的长音频探索位'],
  ['BV1docu6', '在中国最孤独的车站，守候一天只有一班的列车', '盗月社食遇记', 1048, '生活', ['旅行', '人文'], '来自你高满意度的“慢旅行”主题'],
  ['BV1anime7', '如果把经典动画的运镜搬进现实，会发生什么？', '影视飓风', 611, '影视', ['动画', '摄影'], '摄影 × 动画的跨兴趣探索'],
  ['BV1cat08', '小猫第一次看见扫地机器人，认真研究了半小时', '花花与三猫CatLive', 246, '动物圈', ['猫', '治愈'], '短时长治愈内容，适合现在'],
  ['BV1learn9', '为什么我们总在睡前刷手机？神经科学的答案', '芳斯塔芙', 934, '知识', ['心理', '睡眠'], '与你收藏的睡眠主题相近'],
  ['BV1vlog0', '普通人的周末：逛菜场、修椅子、等一场雨', '极地手记', 782, '生活', ['VLOG', '慢生活'], '你偏好的低刺激叙事'],
  ['BV1pixel1', '我用 30 天做了一座会呼吸的像素城市', '独立菌儿', 1309, '游戏', ['像素', '开发日志'], '游戏开发主题的优质长尾内容'],
  ['BV1dance2', '和 100 位陌生人在江边跳一支日落舞', '欣小萌有点污', 331, '舞蹈', ['编舞', '日落'], '基础推荐中的新分区探索'],
] as const

export const fixtureFeed = (mode: string = 'shadow'): FeedRun => {
  const actualMode = mode === 'auto' || mode === 'rerank' ? 'mine' : mode === 'interleave' ? 'interleaving' : mode
  return {
    runId: `fixture-run-${Date.now()}`,
    mode: actualMode,
    algorithmVersion: 'cocoon-v0.2-personalized',
    randomSeed: 72491,
    createdAt: new Date().toISOString(),
    fixture: true,
    provider: { state: 'healthy', label: '演示数据', source: 'fixture' },
    filterStatus: { state: 'applied', removed: 2, remaining: 12, activeCount: 2, matched: 5, reordered: true, policyAdjusted: true, displayed: 12, backfilled: 2, shortfall: 0, reasons: ['过滤“高强度工业 MC”', '优先“低刺激慢生活”3 条'] },
    candidates: videos.map(([bvid, title, upName, duration, category, tags, reason], index) => ({
      impressionId: `fixture-${Date.now()}-${index}`,
      bvid,
      title,
      upName,
      duration,
      category,
      tags: [...tags],
      reason,
      source: (index === 4 || index === 11) && actualMode !== 'shadow'
        ? '探索位'
        : actualMode === 'shadow'
          ? index % 4 === 0 ? '首页筛选' : '首页原序'
          : actualMode === 'interleaving' && index % 2 === 0
            ? '首页原序'
          : 'Cocoon 重排',
      position: index + 1,
      officialPosition: index % 4 === 0 ? index + 3 : index + 1,
      modelPosition: index + 1,
      score: 0.82 - index * 0.025,
      url: `https://www.bilibili.com/video/${bvid}`,
      activeInteractions: index === 0 ? ['LIKE', 'COIN'] : index === 1 ? ['FOLLOW'] : [],
    })),
  }
}

export const fixtureParse = (text: string): ParsedInstruction => {
  const nextOnly = /今天|这次|下一次|现在/.test(text)
  const negative = /不喜欢|不要|少点|别/.test(text)
  const target = text
    .replace(/我|今天|这次|下一次|现在|想看|喜欢|不喜欢|不要|少点|别|来点|的/g, '')
    .trim() || '未识别主题'
  return {
    parseId: `fixture-parse-${Date.now()}`,
    originalText: text,
    parseConfidence: target === '未识别主题' ? 0.62 : 0.94,
    requiresConfirmation: !nextOnly,
    clarification: target === '未识别主题' ? '你希望哪一类内容变多或变少？' : undefined,
    actions: [{
      actionId: `action-${Date.now()}`,
      direction: negative ? 'negative' : 'positive',
      target,
      lifecycle: nextOnly ? 'next_feed' : 'long_term',
      summary: `${negative ? '减少' : '增加'}「${target}」${nextOnly ? '（仅下次刷新）' : '（长期）'}`,
      weight: negative ? -0.55 : 0.55,
      hardFilter: false,
    }],
  }
}

export const fixturePreferences: PreferenceCollection = {
  projectedAt: new Date().toISOString(),
  items: [
    {
      id: 'pref-1', label: '少肝、重探索的游戏', direction: 'positive', lifecycle: 'long_term', weight: 0.68,
      alpha: 8.4, beta: 2.1, confidence: 0.94, evidenceCount: 12, status: 'active', source: '用户确认',
      updatedAt: isoAgo(7), effect: '排序加权 · 最高 +0.18',
      events: [
        { id: 'pe-13', type: 'EVIDENCE_ADDED', createdAt: isoAgo(7), summary: '完整看完独立游戏评测，满意度 0.82', alpha: 8.4, beta: 2.1 },
        { id: 'pe-12', type: 'CONFIRMED', createdAt: isoAgo(72), summary: '你确认了这条长期偏好', alpha: 6, beta: 2 },
        { id: 'pe-11', type: 'CREATED', createdAt: isoAgo(73), summary: '由自然语言指令创建' },
      ],
    },
    {
      id: 'pref-2', label: '低刺激的慢生活叙事', direction: 'positive', lifecycle: 'long_term', weight: 0.42,
      alpha: 5.2, beta: 2.8, confidence: 0.79, evidenceCount: 6, status: 'active', source: '异常回答',
      updatedAt: isoAgo(28), effect: '排序加权 · 最高 +0.11',
      events: [
        { id: 'pe-22', type: 'EVIDENCE_ADDED', createdAt: isoAgo(28), summary: '观看慢旅行纪录片 17 分钟', alpha: 5.2, beta: 2.8 },
        { id: 'pe-21', type: 'CREATED', createdAt: isoAgo(120), summary: '你回答“更喜欢安静的讲述方式”', alpha: 4, beta: 2 },
      ],
    },
    {
      id: 'pref-3', label: '超长 MC 工业生存', direction: 'negative', lifecycle: 'long_term', weight: -0.35,
      alpha: 2.9, beta: 3.2, confidence: 0.44, evidenceCount: 4, status: 'sleeping', source: '行为推断',
      updatedAt: isoAgo(53), effect: '影子观察，不影响排序',
      events: [
        { id: 'pe-32', type: 'EVIDENCE_ADDED', createdAt: isoAgo(53), summary: '跳过 3 条工业生存后点击轻量生存', alpha: 2.9, beta: 3.2 },
        { id: 'pe-31', type: 'CREATED', createdAt: isoAgo(170), summary: '根据重复跳过行为推断', alpha: 2, beta: 2 },
      ],
    },
  ],
}

export const fixtureQuestion: AnomalyQuestion = {
  id: 'question-demo-1',
  text: '你刚刚跳过了几条 MC 生存，却点开了籽岷这条。更接近下面哪种原因？',
  context: '回答只会帮助理解这一次差异，不会直接屏蔽整个分区。',
  scope: 'minecraft-survival-style',
  createdAt: new Date().toISOString(),
  options: [
    { id: 'lighter', label: '这条没那么肝', detail: '更喜欢轻量、节奏快的生存' },
    { id: 'creator', label: '喜欢这个 UP 的风格', detail: '讲述方式比题材更重要' },
    { id: 'fresh', label: '封面/标题更有意思', detail: '只是这一条更吸引我' },
    { id: 'other', label: '都不是', detail: '暂时不形成偏好' },
  ],
}

export const fixtureMetrics: Metrics = {
  satisfaction: {
    worth: 14,
    rated: 20,
    worthRate: 0.7,
    daily: [
      { date: '07-09', worth: 2, ratings: 3, worthRate: 2 / 3 },
      { date: '07-10', worth: 0, ratings: 0, worthRate: null },
      { date: '07-11', worth: 3, ratings: 4, worthRate: 0.75 },
      { date: '07-12', worth: 4, ratings: 5, worthRate: 0.8 },
      { date: '07-13', worth: 2, ratings: 3, worthRate: 2 / 3 },
      { date: '07-14', worth: 3, ratings: 5, worthRate: 0.6 },
    ],
  },
  engagement: {
    averageWatchReward: 0.63,
    outcomes: 27,
    seriousImpressions: 268,
    coverageRate: 27 / 268,
    daily: [],
  },
  utility: {
    score: 0.064,
    seriousImpressions: 268,
    daily: [],
  },
  activeDays: 4,
  validImpressions: 268,
  attributedWatches: 27,
  averageReward: 0.63,
  relativeLift: 0.071,
  winProbability: 0.91,
  bounceRate: 0.12,
  coverageDelta: -0.04,
  phase: 'shadow',
  phaseLabel: '影子观察',
  daily: [
    { date: '07-09', reward: 0.54, impressions: 38, watches: 4 },
    { date: '07-10', reward: 0.61, impressions: 52, watches: 6 },
    { date: '07-11', reward: 0.58, impressions: 41, watches: 4 },
    { date: '07-12', reward: 0.67, impressions: 49, watches: 5 },
    { date: '07-13', reward: 0.64, impressions: 36, watches: 3 },
    { date: '07-14', reward: 0.69, impressions: 52, watches: 5 },
  ],
  reasons: [
    { label: 'UP 风格', value: 34 },
    { label: '主题匹配', value: 29 },
    { label: '时长合适', value: 21 },
    { label: '探索发现', value: 16 },
  ],
}

export const fixtureHealth: SystemHealth = {
  overall: 'healthy',
  version: '0.1.0-local',
  fixture: true,
  provider: { state: 'healthy', label: '演示适配器', riskCount7d: 0, source: 'fixture' },
  database: { state: 'healthy', detail: 'WAL 已启用', lastBackupAt: isoAgo(6) },
  llm: {
    cloudEnabled: false,
    deepseek: { state: 'disabled', model: 'deepseek-v4-flash' },
    kimi: { state: 'disabled', model: 'kimi-k2.6' },
  },
  pendingAttribution: 2,
  backupPath: 'D:\\CocoonBackups',
}

export const fixtureRollbackPreview = (targetAt: string): RollbackPreview => ({
  targetAt,
  eventCount: 2,
  changes: [
    { preferenceId: 'pref-1', label: '少肝、重探索的游戏', from: '权重 0.68', to: '权重 0.55' },
    { preferenceId: 'pref-3', label: '超长 MC 工业生存', from: '休眠', to: '尚未创建' },
  ],
})
