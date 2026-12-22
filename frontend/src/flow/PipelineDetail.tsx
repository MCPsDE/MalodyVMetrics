import { useEffect, useId, useRef, useState } from 'react';
import { ArrowDown, ArrowLeft, ArrowRight, Check, Download, Layers3, LoaderCircle, RefreshCw } from 'lucide-react';
import { getSegmentLifecycle } from '../api';
import type { JsonRecord, SegmentLifecycle, SegmentLifecycleNode } from '../types';
import { formatted, label, nodeData, numericalMetrics, number, record, rows } from './model';
import { AccuracyPlot, CounterBars, DensityStrip, EventTable, FragmentTimeline, IntervalTimeline, LaneMapping, PatternTimeline, PianoRoll } from './Timeline';
import { AccuracyWindows, FusionGraph, SelectionGraph } from './ScoringStages';
import RawStageData from './RawStageData';
import InputEventTimeline from './InputEventTimeline';
import { fragmentIdFromSegmentId } from '../segmentLifecycleView';

type Props = {
  analysisId: string;
  segmentId: string;
  initial?: SegmentLifecycle | null;
};

function SourceCards({ nodes }: { nodes: SegmentLifecycleNode[] }) {
  return <div className="flow-sources">{['chart_source', 'replay_source'].map((stage) => {
    const data = nodeData(nodes, stage);
    return <article key={stage}><span>{label(stage)}</span><strong>{String(data.chart_name ?? data.replay_name ?? '未记录名称')}</strong><details className="flow-source-fingerprint"><summary>{stage === 'chart_source' ? '谱面哈希' : '回放 SHA-256'}</summary><code>{String(data.chart_hash ?? data.replay_sha256 ?? '—')}</code></details></article>;
  })}</div>;
}

function StageContent({ node, preview, segment, analysisId }: {
  node: SegmentLifecycleNode; preview: JsonRecord; segment: JsonRecord; analysisId: string;
}) {
  const data = record(node.data);
  const metrics = numericalMetrics(data);
  const start = number(preview.view_start_ms) ?? 0;
  const end = number(preview.view_end_ms) ?? start + 8000;
  const notes = rows(preview.transformed_notes);
  const observations = rows(preview.observations);
  const stage = node.stage;
  const module = record(data.module);
  const difficultyMaximum = Math.max(1, Math.abs(Number(data.rc_value) || 0), Math.abs(Number(data.ln_value) || 0));
  const counters = ['lane_counts', 'family_counts', 'subtype_counts', 'duration_class_counts', 'kind_counts'];
  const innerNotes = record(data.notes);
  return <div className="flow-stage-content">
    {metrics.length > 0 && <div className="flow-metrics">{metrics.map(([name, value], index) => <div key={`${name}-${index}`}><span>{name}</span><strong>{formatted(value)}</strong></div>)}</div>}
    {stage === 'chart_parse' && preview.available === true && <PianoRoll notes={rows(preview.original_notes)} start={start * Number(preview.playback_rate ?? 1)} end={end * Number(preview.playback_rate ?? 1)} original />}
    {stage === 'chart_transform' && <LaneMapping data={data} />}
    {stage === 'replay_parse' && <>
      <CounterBars data={rows(preview.input_events).reduce<Record<string, number>>((counts, event) => {
        const kind = event.kind === 'indexed_down' ? '按下' : '抬起';
        counts[kind] = (counts[kind] ?? 0) + 1;
        return counts;
      }, {})} />
      <InputEventTimeline events={rows(preview.input_events)} start={start} end={end} />
    </>}
    {['chart_transform', 'sparse_excerpt', 'segment'].includes(stage) && preview.available === true && <PianoRoll notes={stage === 'segment' ? notes.filter((note) => Number(note.start_ms) >= Number(segment.start_ms) && Number(note.start_ms) <= Number(segment.end_ms)) : notes} start={start} end={end} />}
    {stage === 'alignment' && <><PianoRoll notes={notes} observations={observations} start={start} end={end} /><CounterBars data={record(record(data.head_observations).kind_counts)} /><div className="flow-equation">Δ = 谱面时间 − 实际输入时间 · 正值提前，负值滞后</div><EventTable observations={observations} /></>}
    {stage === 'classification' && <PatternTimeline patterns={rows(preview.classification_intervals)} start={Number(record(preview.transformed_density).start_ms ?? 0)} end={Number(record(preview.transformed_density).end_ms ?? 1)} />}
    {['labels', 'classification', 'sparse_excerpt'].includes(stage) && <IntervalTimeline intervals={data.intervals_ms ?? preview.intervals_ms} start={Number(record(preview.transformed_density).start_ms ?? 0)} end={Number(record(preview.transformed_density).end_ms ?? 1)} />}
    {stage === 'segmentation' && <FragmentTimeline data={data} selectedId={typeof preview.template_id === 'string' ? preview.template_id : undefined} />}
    {stage === 'accuracy' && <><AccuracyWindows data={data} /><AccuracyPlot observations={observations} windowMs={Number(segment.window_ms ?? 100)} builtin={preview.builtin_baka === true} scope={String(segment.scope)} /><EventTable observations={observations.filter((event) => event.in_excerpt !== false)} /></>}
    {stage === 'difficulty' && <div className="difficulty-comparison">{['rc_value', 'ln_value'].map((key) => <div key={key}><span>{key === 'rc_value' ? 'RC' : 'LN'}</span><strong>{formatted(data[key], 5)}</strong><div className="difficulty-scale"><i style={{ width: `${Math.abs(Number(data[key]) || 0) / difficultyMaximum * 100}%` }} /></div></div>)}</div>}
    {stage === 'selection' && <SelectionGraph data={data} analysisId={analysisId} segmentId={String(segment.id)} dimensionId={String(segment.dimension_id)} />}
    {stage === 'dimension_score' && <FusionGraph data={data} fragmentId={fragmentIdFromSegmentId(String(segment.id ?? ''))} />}
    {counters.map((key) => Object.keys(record(data[key] ?? innerNotes[key])).length > 0 ? <CounterBars key={key} data={record(data[key] ?? innerNotes[key])} /> : null)}
    {module.id !== undefined && <div className="flow-module"><Layers3 size={16} /><strong>{String(module.id)}</strong><span>{String(module.version ?? '')}</span>{typeof data.cache_key === 'string' && <code title={data.cache_key}>cache · {data.cache_key.slice(0, 14)}</code>}</div>}
    {!node.available && <div className="flow-missing">{node.missing_reason ?? '该阶段未保存快照'}</div>}
    <RawStageData data={node.data} />
  </div>;
}

export default function PipelineDetail({ analysisId, segmentId, initial }: Props) {
  const flowId = useId().replaceAll(':', '');
  const [lifecycle, setLifecycle] = useState<SegmentLifecycle | null>(initial ?? null);
  const [stage, setStage] = useState('chart_transform');
  const [view, setView] = useState<{ start: number; end: number } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [retryNonce, setRetryNonce] = useState(0);
  const sequence = useRef(0);
  useEffect(() => { setLifecycle(initial ?? null); setView(null); }, [analysisId, segmentId, initial]);
  useEffect(() => {
    if (!view && initial) return;
    const current = ++sequence.current;
    const controller = new AbortController();
    setBusy(true);
    setError('');
    const handle = window.setTimeout(() => {
      getSegmentLifecycle(analysisId, segmentId, view ?? undefined, controller.signal)
        .then((data) => { if (!controller.signal.aborted && sequence.current === current) setLifecycle(data); })
        .catch((failure: unknown) => { if (!controller.signal.aborted && sequence.current === current) setError(failure instanceof Error ? failure.message : '流程读取失败'); })
        .finally(() => { if (!controller.signal.aborted && sequence.current === current) setBusy(false); });
    }, view ? 180 : 0);
    return () => { controller.abort(); window.clearTimeout(handle); };
  }, [analysisId, segmentId, initial, view, retryNonce]);
  if (!lifecycle) return <div className="flow-loading">{error || <><LoaderCircle className="spin" size={20} />读取真实处理数据…</>}{error && <button type="button" className="button button-quiet button-small" onClick={() => setRetryNonce((value) => value + 1)}><RefreshCw size={15} />重试</button>}</div>;
  const nodes = lifecycle.nodes;
  const current = nodes.find((node) => node.stage === stage) ?? nodes[0];
  const preview = record(lifecycle.preview);
  const segment = nodeData(nodes, 'segment');
  const start = number(preview.view_start_ms) ?? number(segment.start_ms) ?? 0;
  const end = number(preview.view_end_ms) ?? start + 8000;
  const minimum = number(record(preview.transformed_density).start_ms) ?? 0;
  const maximum = number(record(preview.transformed_density).end_ms) ?? end;
  function shift(amount: number) {
    const nextStart = Math.max(minimum, Math.min(Math.max(minimum, maximum - (end - start)), start + amount));
    setView({ start: nextStart, end: nextStart + end - start });
  }
  function exportSnapshot() {
    const url = URL.createObjectURL(new Blob([JSON.stringify(lifecycle, null, 2)], { type: 'application/json' }));
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = `malody-flow-${segmentId.replaceAll(':', '-')}.json`;
    anchor.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 0);
  }
  const stagePanelId = `${flowId}-stage-panel`;
  const stageStatusId = `${flowId}-stage-status`;
  const currentStageId = current ? `${flowId}-stage-${current.stage}` : undefined;
  return <div className="pipeline-detail">
    <header className="flow-detail-header"><h3>片段加工过程</h3><button type="button" className="button button-quiet button-small" aria-label="导出片段加工完整快照" onClick={exportSnapshot}><Download size={17} />导出快照</button></header>
    <SourceCards nodes={nodes} />
    <div className="flow-stepper" role="tablist" aria-label="片段完整处理链路">{nodes.map((node, index) => {
      const tabId = `${flowId}-stage-${node.stage}`;
      const isSelected = current?.stage === node.stage;
      return <div className="flow-stepper-item" key={node.stage}><button id={tabId} role="tab" type="button" onClick={() => setStage(node.stage)} className={`flow-stage-button ${isSelected ? 'active' : ''} ${node.available ? 'has-data' : ''}`} aria-selected={isSelected} aria-controls={stagePanelId} aria-current={isSelected ? 'step' : undefined}><span>{node.available ? <Check size={12} /> : String(index + 1).padStart(2, '0')}</span>{label(node.stage)}</button>{index < nodes.length - 1 && <ArrowRight size={14} className="flow-stepper-arrow" aria-hidden="true" />}</div>;
    })}</div>
    {preview.available === true && <div className="flow-time-controls">
      <DensityStrip density={record(preview.transformed_density)} selection={[start, end]} onSelect={(time) => setView({ start: time, end: time + end - start })} />
      <div className="flow-time-toolbar"><button type="button" onClick={() => shift(-(end - start))} aria-label="上一时间窗口" aria-controls={stagePanelId}><ArrowLeft size={15} /></button><strong>{formatted(start / 1000)} – {formatted(end / 1000)} s</strong><button type="button" onClick={() => shift(end - start)} aria-label="下一时间窗口" aria-controls={stagePanelId}><ArrowRight size={15} /></button><label>窗口<select value={end - start} onChange={(event) => setView({ start, end: start + Number(event.target.value) })} aria-controls={stagePanelId}>{[2000, 4000, 8000, 16000, 32000].map((size) => <option key={size} value={size}>{size / 1000} 秒</option>)}</select></label><button type="button" onClick={() => setView({ start: Number(segment.start_ms ?? minimum), end: Number(segment.start_ms ?? minimum) + 8000 })} aria-controls={stagePanelId}>定位本片段</button>{busy && <LoaderCircle className="spin" size={15} aria-hidden="true" />}</div>
      <div id={stageStatusId} className="flow-fetch-status" role="status" aria-live="polite" aria-atomic="true">{busy ? '正在读取此时间窗口…' : view ? '时间窗口已更新' : '已读取当前片段窗口'}</div>
    </div>}
    {!preview.available && <div className="flow-missing" role="status">此历史结果没有可定位的谱面解析快照，时间轴不可用。</div>}
    {error && <div className="flow-error" role="alert" aria-live="assertive">{error}<button type="button" className="button button-quiet button-small" onClick={() => setRetryNonce((value) => value + 1)}><RefreshCw size={15} />重试</button></div>}
    {current && <article id={stagePanelId} className="flow-selected-stage" role="tabpanel" tabIndex={0} aria-labelledby={currentStageId} aria-busy={busy} aria-describedby={stageStatusId}><header><span className="flow-stage-number">{String(nodes.indexOf(current) + 1).padStart(2, '0')}</span><h3>{label(current.stage)}</h3><span className={`flow-data-state ${current.available ? 'is-available' : ''}`}>{current.available ? '已记录' : '缺少快照'}</span></header><StageContent node={current} preview={preview} segment={segment} analysisId={analysisId} /></article>}
    <div className="flow-outcome"><ArrowDown size={16} /><span>{String(segment.category ?? segment.dimension_id ?? '')}</span><strong>{formatted(segment.score, 5)}</strong><span>片段表现</span></div>
  </div>;
}
