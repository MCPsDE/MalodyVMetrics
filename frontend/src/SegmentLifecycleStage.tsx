import type { ReactNode } from 'react';
import type { DimensionRecord, JsonRecord, SegmentLifecycleNode } from './types';
import SegmentAbilityDetails from './SegmentAbilityDetails';
import { bucketLabel, formatNumber, lifecycleBudgetScores, numeric, recordOf, selectedBuckets } from './segmentLifecycleView';

type SegmentLifecycleStageProps = {
  node: SegmentLifecycleNode;
  label: string;
  icon: ReactNode;
  isLast: boolean;
  segmentNode?: SegmentLifecycleNode;
  dimensions: DimensionRecord[];
  selectedFusion?: string;
};

const FIELD_LABELS: Record<string, string> = {
  replay_sha256: '回放 SHA-256',
  replay_path: '回放路径',
  source: '数据来源',
  chart_hash: '谱面哈希',
  chart_path: '谱面路径',
  id: '片段标识',
  dimension_id: '维度 ID',
  parent_id: '上级维度 ID',
  dimension_level: '维度层级',
  scope: '类型',
  duration_class: '时长类型',
  start_ms: '开始时间',
  end_ms: '结束时间',
  duration_seconds: '分类时长',
  timeline_duration_seconds: '时间线时长',
  difficulty: '难度 D',
  accuracy: '片段 ACC',
  score: '片段融合值',
  window_ms: '实际判窗',
  selected_for_budgets: '实际入选预算桶',
  event_count: '输入事件数',
  note_count: '音符数',
  head_count: '头判数',
  tail_count: '尾判数',
  matched_count: '匹配数',
  miss_count: 'Miss 数',
  player_name: '回放玩家名称',
  user_id: '回放用户 ID',
  replay_version: '回放版本',
  chart_version: '谱面版本',
  ruleset: '规则集',
  key_to_lane: '按键轨道映射',
  alignment_ratio: '对齐比例',
  unmatched_count: '未匹配事件数',
  timing_delta_ms: '时序偏差',
  audio_offset_ms: '音频偏移',
  accepted_count: '接受数',
  mode: '模式',
  key_count: '键数',
  mods: 'Mods',
  valid: '筛选通过',
  filter_reason: '过滤原因',
};

function displayValue(key: string, value: unknown): string {
  if (value === null || value === undefined) return '未保存';
  if (key === 'source') return value === 'malody' ? 'MalodyV' : value === 'osu' ? 'osu!mania' : String(value);
  if (key === 'duration_class' && typeof value === 'string') return bucketLabel(value);
  if (key === 'selected_for_budgets' && Array.isArray(value)) return value.length ? value.map(String).map(bucketLabel).join(' / ') : '未入选';
  if (typeof value === 'boolean') return value ? '是' : '否';
  if (numeric(value) !== undefined && typeof value !== 'object') {
    if (key.endsWith('_ms')) return `${formatNumber(value, 0)} ms`;
    if (key.endsWith('_seconds')) return `${formatNumber(value)} s`;
    if (key === 'accuracy') return `${formatNumber(value, 2)}%`;
  }
  if (typeof value === 'string' || typeof value === 'number') return String(value);
  if (Array.isArray(value)) return value.map((item) => displayValue('', item)).join(' / ') || '空记录';
  return Object.entries(recordOf(value)).map(([field, nested]) => `${FIELD_LABELS[field] ?? field}：${displayValue(field, nested)}`).join(' · ') || '空记录';
}

function MetricsGrid({ data }: { data: JsonRecord }) {
  const metrics = Object.entries(data).filter(([key, value]) =>
    !['replay_name', 'chart_name', 'label', 'category'].includes(key)
    && value !== null && value !== undefined,
  );
  if (!metrics.length) return null;
  return (
    <dl className="lineage-metrics">
      {metrics.map(([key, value]) => (
        <div className={`lineage-metric ${key.endsWith('_hash') || key.endsWith('_sha256') || key.endsWith('_path') || key.endsWith('_id') || key === 'id' ? 'lineage-metric-wide' : ''}`} key={key}>
          <dt>{FIELD_LABELS[key] ?? key.replaceAll('_', ' ')}</dt>
          <dd>{displayValue(key, value)}</dd>
        </div>
      ))}
    </dl>
  );
}

function SegmentProcessingGraphic({ data }: { data: JsonRecord }) {
  const start = numeric(data.start_ms);
  const end = numeric(data.end_ms);
  const difficulty = numeric(data.difficulty);
  const accuracy = numeric(data.accuracy);
  const score = numeric(data.score);
  const hasInterval = start !== undefined && end !== undefined && end > start;
  return (
    <div className="lineage-segment-graphic">
      {hasInterval && (
        <figure className="lineage-interval">
          <figcaption>节选时间区间 · 跨度 {formatNumber((end - start) / 1000)} s</figcaption>
          <div className="lineage-interval-track" role="img" aria-label={`片段时间区间 ${formatNumber(start, 0)} 至 ${formatNumber(end, 0)} 毫秒`}><span /></div>
          <div className="lineage-interval-labels"><strong>{formatNumber(start, 0)} ms</strong><strong>{formatNumber(end, 0)} ms</strong></div>
        </figure>
      )}
      {(difficulty !== undefined || accuracy !== undefined || score !== undefined) && (
        <figure className="lineage-processing">
          <figcaption>当前片段 · 已保存的难度、ACC 与融合结果</figcaption>
          <div className="lineage-processing-chain">
            <div className="lineage-processing-inputs">
              <div><span>难度 D</span><strong>{formatNumber(difficulty)}</strong></div>
              <div><span>ACC{numeric(data.window_ms) === undefined ? '' : ` · ${formatNumber(data.window_ms, 0)} ms`}</span><strong>{accuracy === undefined ? '未保存' : `${formatNumber(accuracy, 2)}%`}</strong></div>
            </div>
            <span className="lineage-processing-arrow" aria-hidden="true">→</span>
            <div className="lineage-processing-result"><span>片段融合值</span><strong>{formatNumber(score)}</strong></div>
          </div>
        </figure>
      )}
    </div>
  );
}

export default function SegmentLifecycleStage(props: SegmentLifecycleStageProps) {
  const data = recordOf(props.node.data);
  const isScoreStage = props.node.stage === 'dimension_score';
  const segmentData = props.node.stage === 'segment' ? data : recordOf(props.segmentNode?.data);
  const budgets = isScoreStage ? lifecycleBudgetScores(segmentData, data, props.dimensions, props.selectedFusion) : [];
  const rows = budgets.flatMap((budget) => budget.rows);
  const hasScore = rows.some((row) => row.score !== undefined);
  const hasSavedData = Object.values(data).some((value) => value !== null && value !== undefined);
  const partiallyAvailable = !props.node.available && hasSavedData;
  const available = isScoreStage ? hasScore : props.node.available && hasSavedData;
  const buckets = selectedBuckets(segmentData);
  const status = isScoreStage
    ? buckets === undefined ? '入选记录未保存'
      : !buckets.length ? '未入选预算'
        : rows.length > 0 && rows.every((row) => row.score !== undefined) ? '全部口径有值'
          : hasScore ? '部分口径有值' : '聚合值未保存'
    : available ? '有记录' : partiallyAvailable ? '部分记录' : '未保存快照';
  const title = data.replay_name ?? data.chart_name ?? data.label ?? data.category
    ?? (isScoreStage ? segmentData.category ?? segmentData.dimension_id : undefined);

  return (
    <>
      <article className={`lineage-node ${available ? '' : 'lineage-node-unavailable'} ${partiallyAvailable ? 'lineage-node-partial' : ''} ${isScoreStage ? 'lineage-node-result' : ''}`}>
        <span className="lineage-node-icon" aria-hidden="true">{props.icon}</span>
        <div className="lineage-node-main">
          <header className="lineage-stage-heading"><span>{props.label}</span><span className="lineage-node-state">{status}</span></header>
          {title !== undefined && title !== null && <strong>{String(title)}</strong>}
          {isScoreStage ? (
            <SegmentAbilityDetails segmentData={segmentData} dimensions={props.dimensions} budgets={budgets} missingReason={props.node.missing_reason} />
          ) : hasSavedData ? (
            <>
              {props.node.stage === 'segment' && <SegmentProcessingGraphic data={data} />}
              <MetricsGrid data={data} />
              {props.node.missing_reason && <p className="lineage-stage-missing-reason">{props.node.missing_reason}</p>}
            </>
          ) : (
            <p className="lineage-stage-missing-reason">{props.node.missing_reason || '此阶段未保存可展示的数值快照。'}</p>
          )}
        </div>
      </article>
      {!props.isLast && <div className="lineage-connector"><span /></div>}
    </>
  );
}
