import { useEffect, useState } from 'react';
import { ArrowRight, Check, CircleHelp, CircleX } from 'lucide-react';
import type { JsonRecord } from '../types';
import { formatted, label, record, rows } from './model';

type Props = {
  replay: JsonRecord;
  nodes: JsonRecord[];
  dimensions: JsonRecord;
};

type StageView = {
  id: string;
  data: JsonRecord;
  available: boolean;
  rejected: boolean;
  reason: string;
};

const STAGE_ORDER = ['chart_parse', 'replay_parse', 'chart_transform', 'alignment', 'classification', 'labels', 'sparse_excerpt', 'segmentation'];

function numeric(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) ? value : undefined;
}

function Metrics({ values }: { values: Array<[string, unknown]> }) {
  const available = values.filter(([, value]) => numeric(value) !== undefined || (typeof value === 'string' && value.trim().length > 0));
  return available.length ? <div className="replay-stage-metrics">{available.map(([name, value]) => <div key={name}><span>{name}</span><strong>{numeric(value) === undefined ? String(value) : formatted(value, 0)}</strong></div>)}</div> : null;
}

function Bars({ data, title }: { data: JsonRecord; title: string }) {
  const entries = Object.entries(data).filter((entry): entry is [string, number] => numeric(entry[1]) !== undefined);
  if (!entries.length) return <div className="replay-stage-unavailable">此阶段没有保存可绘制的分类数量。</div>;
  const maximum = entries.reduce((value, [, count]) => Math.max(value, count), 1);
  return <section className="replay-stage-chart" aria-label={title}>
    <h4>{title}</h4>
    <div className="replay-stage-bars">{entries.map(([name, count]) => <div className="replay-stage-bar-row" key={name}>
      <span title={name}>{name}</span><div><i style={{ width: `${Math.max(0, count) / maximum * 100}%` }} /></div><b>{formatted(count, 0)}</b>
    </div>)}</div>
  </section>;
}

function NoteComparison({ before, after }: { before: JsonRecord; after: JsonRecord }) {
  const metrics = [
    ['音符', numeric(before.note_count), numeric(after.note_count)],
    ['单键', numeric(before.tap_count), numeric(after.tap_count)],
    ['长按', numeric(before.hold_count), numeric(after.hold_count)],
  ] as const;
  const maximum = metrics.reduce((value, [, left, right]) => Math.max(value, left ?? 0, right ?? 0), 1);
  if (!metrics.some(([, left, right]) => left !== undefined || right !== undefined)) {
    return <div className="replay-stage-unavailable">变换前后音符统计未保存。</div>;
  }
  return <section className="replay-stage-chart" aria-label="变换前后谱面数量">
    <h4>变换前 → 变换后</h4>
    <div className="replay-stage-compare">
      <span>项目</span><span>原始谱面</span><span>计算谱面</span>
      {metrics.map(([name, left, right]) => <div className="replay-stage-compare-row" key={name}>
        <strong>{name}</strong>
        <div><i style={{ width: `${(left ?? 0) / maximum * 100}%` }} /><b>{formatted(left, 0)}</b></div>
        <div><i style={{ width: `${(right ?? 0) / maximum * 100}%` }} /><b>{formatted(right, 0)}</b></div>
      </div>)}
    </div>
  </section>;
}

function LaneTransform({ data }: { data: JsonRecord }) {
  const transform = record(record(data.mod_transform).lane_mapping);
  const sourceToPlay = Array.isArray(transform.source_to_play_lane)
    ? transform.source_to_play_lane.map((lane) => numeric(lane) ?? -1)
    : [0, 1, 2, 3];
  const changed = sourceToPlay.some((lane, index) => lane !== index);
  return <section className="replay-stage-chart">
    <h4>轨道映射</h4>
    <div className="replay-lane-map">{sourceToPlay.map((lane, source) => <div key={source}><span>原轨 {source + 1}</span><ArrowRight size={16} aria-hidden="true" /><strong>{lane >= 0 ? `游玩轨 ${lane + 1}` : '未映射'}</strong></div>)}</div>
    <p className="replay-stage-note">{changed ? '轨道顺序已按 Mod 变换。' : '轨道顺序保持不变。'} 播放倍率 <b>{formatted(data.playback_rate, 3)}×</b></p>
  </section>;
}

function DeltaSummary({ data }: { data: JsonRecord }) {
  const minimum = numeric(data.min);
  const maximum = numeric(data.max);
  const mean = numeric(data.mean);
  if (minimum === undefined || maximum === undefined) return <div className="replay-stage-unavailable">没有 timing delta 范围数据。</div>;
  const low = Math.min(minimum, 0);
  const high = Math.max(maximum, 0);
  const span = Math.max(1, high - low);
  const x = (value: number) => 24 + (value - low) / span * 952;
  return <section className="replay-stage-chart">
    <h4>Timing delta · 谱面时间 − 输入时间</h4>
    <svg className="replay-delta-plot" viewBox="0 0 1000 88" role="img" aria-label={`delta ${formatted(minimum)} 到 ${formatted(maximum)} 毫秒`}>
      <line className="replay-delta-axis" x1="24" x2="976" y1="34" y2="34" />
      <line className="replay-delta-range" x1={x(minimum)} x2={x(maximum)} y1="34" y2="34" />
      <line className="replay-delta-zero" x1={x(0)} x2={x(0)} y1="14" y2="55" />
      {mean !== undefined && <circle className="replay-delta-mean" cx={x(mean)} cy="34" r="7"><title>平均 {formatted(mean)} ms</title></circle>}
      <text x={x(minimum)} y="78" textAnchor="middle">{formatted(minimum)} ms</text>
      <text x={x(maximum)} y="78" textAnchor="middle">{formatted(maximum)} ms</text>
    </svg>
    <div className="replay-stage-inline-values"><span>平均绝对偏差 <b>{formatted(data.mean_absolute)} ms</b></span><span>提前 <b>{formatted(data.early_count, 0)}</b></span><span>滞后 <b>{formatted(data.late_count, 0)}</b></span></div>
  </section>;
}

function StageVisualization({ stage, dimensions, dimensionNames }: {
  stage: StageView;
  dimensions: JsonRecord;
  dimensionNames: Map<string, string>;
}) {
  const data = stage.data;
  if (!stage.available) return <div className={`replay-stage-unavailable ${stage.rejected ? 'is-rejected' : ''}`} role={stage.rejected ? 'alert' : 'status'}>
    {stage.rejected ? <CircleX size={17} /> : <CircleHelp size={17} />}{stage.reason}
  </div>;

  if (stage.id === 'chart_parse') {
    const notes = record(data.notes);
    const lanes = Object.fromEntries(Object.entries(record(notes.lane_counts)).map(([lane, count]) => [`轨道 ${Number(lane) + 1}`, count]));
    return <><Metrics values={[
      ['轨道数', data.key_count], ['谱面音符', notes.note_count], ['单键', notes.tap_count],
      ['长按', notes.hold_count], ['时长 / 秒', notes.duration_seconds],
    ]} /><Bars data={lanes} title="音符轨道分布" /></>;
  }
  if (stage.id === 'replay_parse') {
    const mods = Array.isArray(data.mods) ? data.mods.map(String) : [];
    return <><Metrics values={[
      ['回放记录', data.record_count], ['输入帧', data.frame_count], ['玩家', data.player_name],
      ['来源', data.source], ['格式', data.format],
    ]} />{mods.length > 0 && <section className="replay-stage-chart"><h4>记录的 Mod</h4><div className="replay-stage-chip-list">{mods.map((mod, index) => <span key={`${mod}-${index}`}>{mod}</span>)}</div></section>}</>;
  }
  if (stage.id === 'chart_transform') {
    const before = record(data.notes_before);
    const after = record(data.notes_after_transform);
    return <><NoteComparison before={before} after={after} /><LaneTransform data={data} /><Metrics values={[
      ['播放倍率', numeric(data.playback_rate) === undefined ? undefined : `${formatted(data.playback_rate, 3)}×`],
      ['变换后时长 / 秒', after.duration_seconds],
    ]} /></>;
  }
  if (stage.id === 'alignment') {
    const heads = record(data.head_observations);
    const tails = record(data.hold_tail_observations);
    const headDelta = record(heads.delta_ms);
    const headKinds = Object.fromEntries(Object.entries(record(heads.kind_counts)).map(([kind, count]) => [kind === 'hold_head' ? '长按头判' : kind === 'tap' ? '单键' : kind, count]));
    return <><Metrics values={[
      ['HEAD 观测', heads.observation_count], ['匹配', heads.matched_count], ['未匹配', heads.unmatched_count],
      ['不可评分', heads.unscorable_count], ['LN 尾判观测', tails.observation_count], ['对齐验证', data.validated === true ? '通过' : data.validated === false ? '未通过' : '—'],
    ]} /><Bars data={headKinds} title="判定事件构成" /><DeltaSummary data={headDelta} /></>;
  }
  if (stage.id === 'classification') return <><Metrics values={[
    ['原始标签区间', data.interval_count], ['分类模式', data.mode],
  ]} /><div className="replay-stage-dual-bars"><Bars data={record(data.family_counts)} title="大类区间" /><Bars data={record(data.subtype_counts)} title="子类区间" /></div></>;
  if (stage.id === 'labels') {
    const rowsForDimensions = Object.entries(dimensions).map(([id, value]) => {
      const dimension = record(value);
      const labelData = record(dimension.labels);
      return { id, name: dimensionNames.get(id) ?? id, intervals: numeric(labelData.merged_interval_count) ?? (Array.isArray(labelData.intervals_ms) ? labelData.intervals_ms.length : 0), covered: numeric(labelData.covered_seconds) ?? 0 };
    });
    const intervalTotal = rowsForDimensions.reduce((sum, item) => sum + item.intervals, 0);
    return <><Metrics values={[
      ['标签维度', numeric(data.dimension_count) ?? rowsForDimensions.length], ['标签区间（逐维度累计）', intervalTotal],
    ]} /><Bars data={Object.fromEntries(rowsForDimensions.map((item) => [item.name, item.intervals]))} title="每个维度的合并区间数" /><div className="replay-stage-inline-values">{rowsForDimensions.map((item) => <span key={item.id}>{item.name} · <b>{formatted(item.covered)} s</b></span>)}</div></>;
  }
  if (stage.id === 'sparse_excerpt') {
    const excerpts = Object.entries(dimensions).map(([id, value]) => {
      const excerpt = record(record(value).sparse_excerpt);
      return { id, name: dimensionNames.get(id) ?? id, data: excerpt };
    }).filter((item) => Object.keys(item.data).length > 0);
    const sourceNotes = excerpts.reduce((maximum, item) => Math.max(maximum, numeric(item.data.source_note_count) ?? 0), 0);
    const retainedNotes = excerpts.reduce((maximum, item) => Math.max(maximum, numeric(item.data.retained_note_count) ?? 0), 0);
    const removedNotes = excerpts.reduce((maximum, item) => Math.max(maximum, numeric(item.data.removed_note_count) ?? 0), 0);
    return <><Metrics values={[
      ['分类数', excerpts.length], ['原始谱面音符', sourceNotes], ['保留音符', retainedNotes], ['移除音符', removedNotes],
    ]} /><section className="replay-stage-chart"><h4>各分类节选结果</h4><div className="replay-stage-dimension-list">{excerpts.map((item) => <div key={item.id}><strong>{item.name}</strong><span>{formatted(item.data.retained_note_count, 0)} 保留</span><span>{formatted(item.data.removed_note_count, 0)} 移除</span></div>)}</div></section><p className="replay-stage-note">分类维度可重叠；原始音符保留原谱时间位置。</p></>;
  }
  const dimensionRows = Object.entries(dimensions).map(([id, value]) => {
    const dimension = record(value);
    const segmentation = record(dimension.segmentation);
    return { id, name: dimensionNames.get(id) ?? id, data: segmentation };
  }).filter((item) => Object.keys(item.data).length > 0);
  const fragments = dimensionRows.reduce((sum, item) => sum + (numeric(item.data.fragment_count) ?? 0), 0);
  const rejected = dimensionRows.reduce((sum, item) => sum + (numeric(item.data.rejected_short_count) ?? 0), 0);
  const bucketCounts = dimensionRows.reduce<Record<string, number>>((counts, item) => {
    for (const [bucket, count] of Object.entries(record(item.data.duration_class_counts))) {
      if (typeof count === 'number') counts[bucket] = (counts[bucket] ?? 0) + count;
    }
    return counts;
  }, {});
  return <><Metrics values={[
    ['分类数', dimensionRows.length],
    ['分类片段累计', numeric(data.fragment_count) ?? fragments],
    ['短片段丢弃累计', numeric(data.rejected_short_count) ?? rejected],
    ['空白切分阈值 / 秒', data.break_gap_seconds], ['最短片段 / 秒', data.minimum_seconds],
  ]} /><Bars data={bucketCounts} title="时长分层计数（分类分别统计）" /><section className="replay-stage-chart"><h4>逐分类切片</h4><div className="replay-stage-dimension-list">{dimensionRows.map((item) => <div key={item.id}><strong>{item.name}</strong><span>{formatted(item.data.fragment_count, 0)} 片段</span><span>{formatted(item.data.rejected_short_count, 0)} 短片段丢弃</span></div>)}</div></section><p className="replay-stage-note">分类区间可能重叠；这里按标签分别计数，不代表互斥的唯一片段数。</p></>;
}

function createStageViews(replay: JsonRecord, nodes: JsonRecord[], dimensions: JsonRecord): { stages: StageView[]; dimensionNames: Map<string, string> } {
  const nodeByStage = new Map<string, JsonRecord>(nodes.map((node) => [String(node.stage), node] as const));
  const labelNode = record(nodeByStage.get('labels')?.data);
  const dimensionNames = new Map<string, string>(rows(labelNode.dimensions).map((item) => [String(item.dimension_id), String(item.label ?? item.dimension_id)] as const));
  const rejection = record(replay.rejection);
  const rejectionStage = typeof rejection.stage === 'string' ? rejection.stage : '';
  const rejectionIndex = STAGE_ORDER.indexOf(rejectionStage);
  const dimensionDataExists = Object.keys(dimensions).length > 0;
  const sourceChart = record(nodeByStage.get('chart_parse')?.data);
  const raw = STAGE_ORDER.map((id) => {
    const node = nodeByStage.get(id);
    const data = { ...record(node?.data) };
    if (id === 'chart_transform') data.notes_before = record(sourceChart.notes);
    const available = node?.available !== false && (node !== undefined || ((id === 'labels' || id === 'sparse_excerpt' || id === 'segmentation') && dimensionDataExists));
    const rejected = rejectionStage === id;
    const stageIndex = STAGE_ORDER.indexOf(id);
    const stageMissingReason = typeof node?.missing_reason === 'string' ? node.missing_reason : '';
    const reason = rejected
      ? String(rejection.reason ?? `${label(id)} 阶段拒绝此回放。`)
      : available ? ''
        : rejectionIndex >= 0 && stageIndex > rejectionIndex
          ? `上游「${label(rejectionStage)}」阶段失败，后续阶段未运行。`
          : rejectionStage && rejectionIndex < 0
            ? `流程在「${label(rejectionStage)}」阶段结束：${String(rejection.reason ?? '输入筛选未通过。')}`
          : id === 'labels' || id === 'sparse_excerpt' || id === 'segmentation'
            ? '分类器没有生成可用标签或片段数据。'
            : stageMissingReason || '该阶段没有保存快照。';
    return { id, data, available: available && !rejected, rejected, reason };
  });
  return { stages: raw, dimensionNames };
}

export default function ReplayStageRail({ replay, nodes, dimensions }: Props) {
  const { stages, dimensionNames } = createStageViews(replay, nodes, dimensions);
  const [selectedId, setSelectedId] = useState(stages[0]?.id ?? '');
  useEffect(() => { setSelectedId(stages[0]?.id ?? ''); }, [replay.replay_sha256, replay.file_name]);
  const selected = stages.find((stage) => stage.id === selectedId) ?? stages[0];
  if (!selected) return <div className="flow-empty-inline">该回放没有阶段记录。</div>;
  const panelId = 'replay-stage-panel';
  const tabId = (stageId: string) => `replay-stage-tab-${stageId.replace(/[^a-zA-Z0-9_-]/g, '-')}`;
  return <section className="replay-stage-rail" aria-label="回放处理链路">
    <nav className="replay-stage-tabs" aria-label="按阶段查看回放处理">
      {stages.map((stage, index) => <button className={`replay-stage-tab ${selected.id === stage.id ? 'is-selected' : ''} ${stage.available ? 'is-available' : stage.rejected ? 'is-rejected' : 'is-unavailable'}`} type="button" key={stage.id} id={tabId(stage.id)} aria-pressed={selected.id === stage.id} aria-current={selected.id === stage.id ? 'step' : undefined} aria-controls={panelId} onClick={() => setSelectedId(stage.id)}>
        <span className="replay-stage-tab-index">{stage.rejected ? <CircleX size={15} /> : stage.available ? <Check size={15} /> : String(index + 1).padStart(2, '0')}</span>
        <strong>{label(stage.id)}</strong><small>{stage.available ? '有数据' : stage.rejected ? '失败' : '未运行'}</small>
      </button>)}
    </nav>
    <article className="replay-stage-selected" id={panelId} aria-labelledby={tabId(selected.id)}>
      <header><div><span>阶段 {String(stages.indexOf(selected) + 1).padStart(2, '0')}</span><h3>{label(selected.id)}</h3></div><span className={`replay-stage-state ${selected.available ? 'is-available' : selected.rejected ? 'is-rejected' : ''}`}>{selected.available ? '已记录' : selected.rejected ? '拒绝于此阶段' : '未运行'}</span></header>
      <div className="replay-stage-selected-content"><StageVisualization stage={selected} dimensions={dimensions} dimensionNames={dimensionNames} /></div>
      {selected.available && Object.keys(selected.data).length > 0 && <details className="flow-raw"><summary>查看阶段原始快照</summary><pre tabIndex={0} aria-label={`${label(selected.id)}原始阶段快照`}>{JSON.stringify(selected.data, null, 2)}</pre></details>}
    </article>
  </section>;
}
