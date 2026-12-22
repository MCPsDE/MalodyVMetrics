import { useEffect, useMemo, useState, type KeyboardEvent } from 'react';
import type { JsonRecord } from '../types';
import { formatted, number, record } from './model';

export function DensityStrip({ density, selection, onSelect }: {
  density: JsonRecord; selection?: [number, number]; onSelect?: (time: number) => void;
}) {
  const bins = Array.isArray(density.bins) ? density.bins.map((value) => Number(value) || 0) : [];
  const maximum = Math.max(1, ...bins);
  const start = number(density.start_ms) ?? 0;
  const end = number(density.end_ms) ?? start + 1;
  const width = 1000 / Math.max(1, bins.length);
  return (
    <div className="density-strip">
      <svg viewBox="0 0 1000 72" role="img" aria-label="全谱音符密度与当前窗口">
        {bins.map((value, index) => <rect className="density-bin" key={index} x={index * width} y={68 - value / maximum * 62} width={Math.max(1, width - 2)} height={Math.max(1, value / maximum * 62)} rx="2" />)}
        {selection && <rect className="density-selection" x={(selection[0] - start) / Math.max(1, end - start) * 1000} width={Math.max(4, (selection[1] - selection[0]) / Math.max(1, end - start) * 1000)} y="1" height="69" rx="4" />}
      </svg>
      {onSelect && <input aria-label="浏览全谱时间轴" type="range" min={start} max={Math.max(start + 1, end - 1000)} step="100" value={selection?.[0] ?? start} aria-valuetext={`当前窗口 ${formatted(selection?.[0] ?? start, 0)} 至 ${formatted(selection?.[1] ?? end, 0)} 毫秒`} onChange={(event) => onSelect(Number(event.target.value))} />}
      <div className="timeline-axis"><span>{formatted(start / 1000)}s</span><span>{bins.reduce((sum, value) => sum + value, 0).toLocaleString()} notes</span><span>{formatted(end / 1000)}s</span></div>
    </div>
  );
}

export function PianoRoll({ notes, observations = [], start, end, original = false }: {
  notes: JsonRecord[]; observations?: JsonRecord[]; start: number; end: number; original?: boolean;
}) {
  const span = Math.max(1, end - start);
  const mapX = (time: number) => 48 + (time - start) / span * 916;
  return (
    <figure className="piano-roll">
      <svg viewBox="0 0 1000 208" role="img" aria-label={original ? '原始谱面四轨音符' : '处理后四轨音符与真实打击事件'}>
        <defs><clipPath id={original ? 'source-roll-clip' : 'processed-roll-clip'}><rect x="48" y="5" width="916" height="174" /></clipPath></defs>
        {[0, 1, 2, 3].map((lane) => <g key={lane}><rect className="roll-lane" x="48" y={8 + lane * 42} width="916" height="38" rx="5" /><text x="18" y={32 + lane * 42}>{lane + 1}</text></g>)}
        {[0, 1, 2, 3, 4].map((tick) => <g key={tick}><line className="roll-grid" x1={48 + tick * 229} x2={48 + tick * 229} y1="8" y2="174" /><text x={48 + tick * 229} y="200" textAnchor={tick === 4 ? 'end' : 'start'}>{formatted((start + span * tick / 4) / 1000)}s</text></g>)}
        <g clipPath={`url(#${original ? 'source-roll-clip' : 'processed-roll-clip'})`}>
          {notes.map((note, index) => {
            const position = mapX(Number(note.start_ms));
            const noteEnd = mapX(Number(note.end_ms ?? note.start_ms));
            return <rect key={`${String(note.id)}-${index}`} className={`roll-note ${note.retained === false ? 'is-removed' : ''} ${note.kind === 'hold' ? 'is-hold' : ''}`} x={position - 2} y={18 + Number(note.lane) * 42} width={Math.max(5, noteEnd - position)} height="17" rx="3"><title>{String(note.id)} · {formatted(note.start_ms)}ms{note.retained === false ? ' · 标签外删除' : ''}</title></rect>;
          })}
          {observations.map((observation, index) => {
            if (number(observation.event_time_ms) === undefined) return null;
            const lane = Number(observation.lane ?? 0);
            const event = mapX(Number(observation.event_time_ms));
            const target = mapX(Number(observation.time_ms));
            return <g key={index} className="roll-event"><line x1={event} x2={target} y1={40 + lane * 42} y2={27 + lane * 42} /><circle cx={event} cy={40 + lane * 42} r="3"><title>真实输入 {formatted(observation.event_time_ms)}ms · Δ {formatted(observation.delta_ms)}ms</title></circle></g>;
          })}
        </g>
      </svg>
      <figcaption><span className="legend-note" />音符 <span className="legend-removed" />标签外音符 <span className="legend-event" />真实按下 / 抬起</figcaption>
    </figure>
  );
}

export function IntervalTimeline({ intervals, start, end }: { intervals: unknown; start: number; end: number }) {
  const pairs = Array.isArray(intervals)
    ? intervals.flatMap((value) => {
      if (!Array.isArray(value) || value.length < 2) return [];
      const left = Number(value[0]);
      const right = Number(value[1]);
      return Number.isFinite(left) && Number.isFinite(right) && right > left ? [[left, right]] : [];
    })
    : [];
  const span = Math.max(1, end - start);
  const [selectedIndex, setSelectedIndex] = useState<number | null>(null);
  const selected = selectedIndex === null ? undefined : pairs[selectedIndex];
  const selectInterval = (index: number) => setSelectedIndex(index);
  const handleIntervalKeyDown = (event: KeyboardEvent<SVGGElement>, index: number) => {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      selectInterval(index);
    }
  };
  if (!pairs.length) return <div className="flow-missing" role="status">未保存有效的标签时间区间。</div>;
  return <figure className="interval-timeline">
    <svg viewBox="0 0 1000 54" role="img" aria-label="标签合并后的真实时间区间">
      <rect className="roll-lane" x="0" y="10" width="1000" height="28" rx="9" />
      {pairs.map(([left, right], index) => <g
        key={index}
        className={`timeline-interval-hit ${selectedIndex === index ? 'is-focused' : ''}`}
        role="button"
        tabIndex={0}
        aria-label={`标签区间 ${index + 1}：${formatted(left, 0)} 至 ${formatted(right, 0)} 毫秒`}
        aria-pressed={selectedIndex === index}
        onClick={() => selectInterval(index)}
        onKeyDown={(event) => handleIntervalKeyDown(event, index)}
      >
        <rect className="interval-band" x={Math.max(0, (left - start) / span * 1000)} width={Math.max(1, (right - left) / span * 1000)} y="12" height="24" rx="4"><title>{formatted(left)}–{formatted(right)}ms</title></rect>
      </g>)}
    </svg>
    <div className="timeline-axis"><span>{formatted(start / 1000)}s</span><span>{pairs.length} 个区间</span><span>{formatted(end / 1000)}s</span></div>
    <details className="timeline-boundary-details" open={selected !== undefined} onToggle={(event) => { if (!event.currentTarget.open) setSelectedIndex(null); }}>
      <summary>读取区间边界</summary>
      <div className="timeline-boundary-list" role="list" aria-label="合并标签区间列表">
        {pairs.map(([left, right], index) => <button type="button" role="listitem" className={selectedIndex === index ? 'is-selected' : ''} aria-pressed={selectedIndex === index} key={`${left}-${right}-${index}`} onClick={() => selectInterval(index)}>
          <span>区间 {index + 1}</span><strong>{formatted(left, 0)}–{formatted(right, 0)} ms</strong>
        </button>)}
      </div>
      {selected && <dl className="timeline-boundary-detail"><div><dt>起点</dt><dd>{formatted(selected[0], 0)} ms</dd></div><div><dt>终点</dt><dd>{formatted(selected[1], 0)} ms</dd></div><div><dt>跨度</dt><dd>{formatted((selected[1] - selected[0]) / 1000)} s</dd></div></dl>}
    </details>
    <figcaption>{pairs.length} 个合并标签区间 · 保留原始空白与绝对时间</figcaption>
  </figure>;
}

export function AccuracyPlot({ observations, windowMs, builtin, scope }: {
  observations: JsonRecord[]; windowMs: number; builtin: boolean; scope: string;
}) {
  const points = useMemo(() => observations.filter((item) => item.participates_in_score !== false && item.in_excerpt !== false && number(item.delta_ms) !== undefined), [observations]);
  const tailWindow = scope === 'LN' ? windowMs * 1.5 : windowMs;
  const maximum = Math.max(tailWindow, ...points.map((point) => Math.abs(Number(point.delta_ms) || 0)), 1);
  const x = (delta: number) => 54 + (delta + maximum) / (2 * maximum) * 884;
  const curve = Array.from({ length: 81 }, (_, index) => {
    const delta = -windowMs + 2 * windowMs * index / 80;
    const value = Math.max(0, 1 - (delta / windowMs) ** 2);
    return `${x(delta)},${162 - value * 126}`;
  }).join(' ');
  const tailCurve = Array.from({ length: 81 }, (_, index) => {
    const delta = -tailWindow + 2 * tailWindow * index / 80;
    return `${x(delta)},${162 - Math.max(0, 1 - (delta / tailWindow) ** 2) * 126}`;
  }).join(' ');
  return <figure className="accuracy-plot"><svg viewBox="0 0 1000 210" role="img" aria-label="Timing delta 与二次 ACC 曲线">
    {[0, .5, 1].map((value) => <g key={value}><line className="roll-grid" x1="54" x2="938" y1={162 - value * 126} y2={162 - value * 126} /><text x="10" y={167 - value * 126}>{value * 100}%</text></g>)}
    <line className="roll-grid" x1={x(0)} x2={x(0)} y1="22" y2="165" />
    {builtin && <polyline className="accuracy-curve" points={curve} />}
    {builtin && scope === 'LN' && <polyline className="accuracy-tail-curve" points={tailCurve} />}
    {points.map((point, index) => <circle key={index} className={point.kind === 'hold_tail' ? 'accuracy-tail' : 'accuracy-head'} cx={x(Number(point.delta_ms))} cy={number(point.baka_value) === undefined ? 175 : 162 - Number(point.baka_value) * 126} r="3"><title>{String(point.note_id)} · Δ {formatted(point.delta_ms)}ms · {point.baka_value === undefined ? '未保存逐事件权重' : `${formatted(Number(point.baka_value) * 100)}%`}</title></circle>)}
    {[-windowMs, 0, windowMs].map((value) => <text x={x(value)} y="193" textAnchor="middle" key={value}>{value > 0 ? '+' : ''}{value}ms</text>)}
  </svg><figcaption>{builtin ? `1 − (Δ / M)² · HEAD ${windowMs}ms${scope === 'LN' ? ` / TAIL ${tailWindow}ms` : ''}` : '自定义 ACC 模块'}</figcaption></figure>;
}

export function CounterBars({ data }: { data: JsonRecord }) {
  const entries = Object.entries(data).filter((entry): entry is [string, number] => typeof entry[1] === 'number');
  const maximum = Math.max(1, ...entries.map(([, count]) => count));
  return <div className="counter-bars">{entries.map(([name, count]) => <div key={name}><span>{name}</span><div><i style={{ width: `${count / maximum * 100}%` }} /></div><b>{formatted(count, 0)}</b></div>)}</div>;
}

export function FragmentTimeline({ data, selectedId }: { data: JsonRecord; selectedId?: string }) {
  const rawFragments = data.fragments;
  if (rawFragments === null || rawFragments === undefined || typeof rawFragments !== 'object' || Array.isArray(rawFragments)) {
    return <div className="flow-missing" role="status">旧快照没有保存逐片段时间几何，无法绘制真实切段轴。</div>;
  }
  type FragmentView = JsonRecord & {
    id: string;
    templateId: string;
    startMs: number;
    endMs: number;
    sourceStartMs: number;
    sourceEndMs: number;
    hasSourceBounds: boolean;
  };
  const fragments = useMemo<FragmentView[]>(() => Object.entries(rawFragments).flatMap(([id, raw]) => {
    const fragment = record(raw);
    const startMs = number(fragment.start_ms);
    const endMs = number(fragment.end_ms);
    if (startMs === undefined || endMs === undefined || endMs <= startMs) return [];
    const sourceBounds = Array.isArray(fragment.source_bounds) ? fragment.source_bounds : [];
    const sourceStartMs = number(fragment.source_start_ms)
      ?? number(fragment.original_start_ms)
      ?? number(sourceBounds[0]);
    const sourceEndMs = number(fragment.source_end_ms)
      ?? number(fragment.original_end_ms)
      ?? number(sourceBounds[1]);
    const validSourceBounds = sourceStartMs !== undefined && sourceEndMs !== undefined && sourceEndMs > sourceStartMs;
    const resolvedSourceStart = validSourceBounds && sourceStartMs !== undefined ? sourceStartMs : startMs;
    const resolvedSourceEnd = validSourceBounds && sourceEndMs !== undefined ? sourceEndMs : endMs;
    return [{
      ...fragment,
      id,
      templateId: String(fragment.template_id ?? id),
      startMs,
      endMs,
      sourceStartMs: resolvedSourceStart,
      sourceEndMs: resolvedSourceEnd,
      hasSourceBounds: validSourceBounds,
    }];
  }), [rawFragments]);
  if (!fragments.length) return <div className="flow-missing" role="status">已保存片段数据，但没有可绘制的有效时间边界。</div>;
  const axisStart = Math.min(...fragments.map((fragment) => Math.min(fragment.startMs, fragment.sourceStartMs)));
  const axisEnd = Math.max(...fragments.map((fragment) => Math.max(fragment.endMs, fragment.sourceEndMs)));
  const axisSpan = Math.max(1, axisEnd - axisStart);
  const rowHeight = 34;
  const height = Math.max(104, fragments.length * rowHeight + 38);
  const [focusedId, setFocusedId] = useState<string | null>(() => {
    const match = fragments.find((fragment) => fragment.id === selectedId || fragment.templateId === selectedId);
    return match?.id ?? fragments[0].id;
  });
  useEffect(() => {
    const match = fragments.find((fragment) => fragment.id === selectedId || fragment.templateId === selectedId);
    if (match) setFocusedId(match.id);
  }, [selectedId, fragments]);
  const focused = fragments.find((fragment) => fragment.id === focusedId) ?? fragments[0];
  const x = (time: number) => (time - axisStart) / axisSpan * 1000;
  const labelBucket = (value: unknown) => ({ burst: '爆发', regular: '常规', endurance: '耐力' } as Record<string, string>)[String(value)] ?? '短片段丢弃';
  const describe = (fragment: typeof fragments[number]) => `片段 ${fragment.templateId}：${formatted(fragment.startMs, 0)} 至 ${formatted(fragment.endMs, 0)} 毫秒，${labelBucket(fragment.duration_class)}`;
  const selectFragment = (id: string) => setFocusedId(id);
  const handleFragmentKeyDown = (event: KeyboardEvent<SVGGElement>, id: string) => {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      selectFragment(id);
    }
  };
  return <figure className="fragment-timeline">
    <figcaption className="fragment-timeline-caption"><strong>真实时间轴上的切段</strong><span>{fragments.length} 个片段 · 起止边界不压缩</span></figcaption>
    <div className="fragment-timeline-scroll">
      <svg viewBox={`0 0 1000 ${height}`} role="img" aria-label={`空白切段后的真实时间轴，共 ${fragments.length} 个片段`}>
        {[0, .25, .5, .75, 1].map((ratio) => <g key={ratio}><line className="fragment-axis-line" x1={ratio * 1000} x2={ratio * 1000} y1="0" y2={height - 22} /><text className="fragment-axis-label" x={ratio * 1000} y={height - 5} textAnchor={ratio === 0 ? 'start' : ratio === 1 ? 'end' : 'middle'}>{formatted((axisStart + axisSpan * ratio) / 1000)}s</text></g>)}
        {fragments.map((fragment, index) => <g
          key={fragment.id}
          className={`fragment-hit-area ${focused.id === fragment.id ? 'is-focused' : ''}`}
          role="button"
          tabIndex={0}
          aria-label={describe(fragment)}
          aria-pressed={focused.id === fragment.id}
          onClick={() => selectFragment(fragment.id)}
          onKeyDown={(event) => handleFragmentKeyDown(event, fragment.id)}
        >
          {fragment.hasSourceBounds && <rect className="fragment-source-band" x={x(fragment.sourceStartMs)} y={8 + index * rowHeight} width={Math.max(2, x(fragment.sourceEndMs) - x(fragment.sourceStartMs))} height="20" rx="4" />}
          <rect className={`fragment-band bucket-${String(fragment.duration_class)}`} x={x(fragment.startMs)} y={11 + index * rowHeight} width={Math.max(3, x(fragment.endMs) - x(fragment.startMs))} height="14" rx="3" />
          <title>{describe(fragment)} · 有效时长 {formatted(fragment.duration_seconds)} 秒 · 源边界 {formatted(fragment.sourceStartMs, 0)}–{formatted(fragment.sourceEndMs, 0)} 毫秒</title>
        </g>)}
      </svg>
    </div>
    <div className="timeline-axis"><span>{formatted(axisStart / 1000)}s</span><span>源边界 / 片段边界</span><span>{formatted(axisEnd / 1000)}s</span></div>
    <details className="timeline-boundary-details" open={focused !== undefined}>
      <summary>读取片段边界与切分结果</summary>
      <div className="timeline-boundary-list" role="list" aria-label="切段列表">
        {fragments.map((fragment) => <button type="button" role="listitem" className={focused.id === fragment.id ? 'is-selected' : ''} aria-pressed={focused.id === fragment.id} key={fragment.id} onClick={() => selectFragment(fragment.id)}>
          <span>{fragment.templateId}</span><strong>{formatted(fragment.startMs, 0)}–{formatted(fragment.endMs, 0)} ms</strong><em>{labelBucket(fragment.duration_class)}</em>
        </button>)}
      </div>
      <dl className="timeline-boundary-detail"><div><dt>模板 ID</dt><dd>{focused.templateId}</dd></div><div><dt>片段边界</dt><dd>{formatted(focused.startMs, 0)}–{formatted(focused.endMs, 0)} ms</dd></div><div><dt>原始源边界</dt><dd>{focused.hasSourceBounds ? `${formatted(focused.sourceStartMs, 0)}–${formatted(focused.sourceEndMs, 0)} ms` : '未保存'}</dd></div><div><dt>有效时长 / 桶</dt><dd>{formatted(focused.duration_seconds)} s · {labelBucket(focused.duration_class)}</dd></div></dl>
    </details>
    <CounterBars data={record(data.duration_class_counts)} />
  </figure>;
}

export function PatternTimeline({ patterns, start, end }: { patterns: JsonRecord[]; start: number; end: number }) {
  const families = [...new Set(patterns.map((pattern) => String(pattern.family)))];
  const span = Math.max(1, end - start);
  return <figure className="pattern-timeline"><svg viewBox={`0 0 1000 ${families.length * 34 + 24}`} role="img" aria-label="分类器原始标签时间区间">{families.map((family, index) => <g key={family}><text x="0" y={index * 34 + 22}>{family}</text><rect className="roll-lane" x="140" y={index * 34 + 5} width="850" height="26" rx="5" /></g>)}{patterns.map((pattern, index) => <rect key={index} className="interval-band" x={140 + (Number(pattern.start_ms) - start) / span * 850} width={Math.max(1, (Number(pattern.end_ms) - Number(pattern.start_ms)) / span * 850)} y={families.indexOf(String(pattern.family)) * 34 + 8} height="20" rx="2"><title>{String(pattern.subtype ?? pattern.family)} · {formatted(pattern.start_ms)}–{formatted(pattern.end_ms)}ms</title></rect>)}</svg></figure>;
}

export function LaneMapping({ data }: { data: JsonRecord }) {
  const mapping = data.preview_lane_mapping ?? record(record(data.mod_transform).lane_mapping).source_to_play_lane;
  const lanes = Array.isArray(mapping) ? mapping.map(Number) : [0, 1, 2, 3];
  return <figure className="lane-mapping"><svg viewBox="0 0 1000 110" role="img" aria-label="Mod 轨道变换">{lanes.map((target, source) => <g key={source}><circle className="mapping-source" cx={125 + source * 250} cy="20" r="17" /><text x={125 + source * 250} y="24" textAnchor="middle">{source + 1}</text><path className="mapping-path" d={`M${125 + source * 250},38 C${125 + source * 250},56 ${125 + target * 250},56 ${125 + target * 250},74`} /><circle className="mapping-target" cx={125 + target * 250} cy="90" r="17" /><text x={125 + target * 250} y="94" textAnchor="middle">{target + 1}</text></g>)}</svg><figcaption>原谱轨道 → 实际游玩轨道 · 播放倍率 {formatted(data.playback_rate, 3)}×</figcaption></figure>;
}

export function EventTable({ observations }: { observations: JsonRecord[] }) {
  const [page, setPage] = useState(0);
  const pageSize = 30;
  const totalPages = Math.max(1, Math.ceil(observations.length / pageSize));
  const currentPage = Math.min(page, totalPages - 1);
  const reasons: Record<string, string> = {
    outside_fragment: '片段外', tail_excluded_from_rc: 'RC 不计尾判', unscorable: '不可评分',
  };
  return <div className="flow-events"><div className="flow-replay-table" role="region" aria-label="逐音符准确度数据" tabIndex={0}><table><thead><tr><th scope="col">Note</th><th scope="col">轨道</th><th scope="col">类型</th><th scope="col">谱面 ms</th><th scope="col">事件 ms</th><th scope="col">Δ ms</th><th scope="col">计分权重</th></tr></thead><tbody>{observations.slice(currentPage * pageSize, (currentPage + 1) * pageSize).map((event, index) => <tr key={index} className={event.participates_in_score === false ? 'event-not-scored' : ''}><td>{String(event.note_id)}</td><td>{Number(event.lane ?? 0) + 1}</td><td>{event.kind === 'hold_tail' ? '尾判' : event.kind === 'hold_head' ? '头判' : '单键'}</td><td>{formatted(event.time_ms)}</td><td>{formatted(event.event_time_ms)}</td><td>{formatted(event.delta_ms)}</td><td>{event.participates_in_score === false ? reasons[String(event.score_reason)] ?? '未计分' : event.matched === false ? 'Miss · 0' : number(event.baka_value) === undefined ? '—' : formatted(event.baka_value, 5)}</td></tr>)}</tbody></table></div><div className="flow-pagination"><button type="button" className="button button-quiet button-small" disabled={!currentPage} onClick={() => setPage(currentPage - 1)}>上一页</button><span>{currentPage + 1} / {totalPages} · {observations.length} 个事件</span><button className="button button-quiet button-small" type="button" disabled={currentPage + 1 >= totalPages} onClick={() => setPage(currentPage + 1)}>下一页</button></div></div>;
}
