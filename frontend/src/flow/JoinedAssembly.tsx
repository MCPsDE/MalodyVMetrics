import { useState } from 'react';
import type { JsonRecord } from '../types';
import { formatted, number, rows } from './model';

export default function JoinedAssembly({ data, fragmentId }: { data: JsonRecord; fragmentId?: string }) {
  const components = rows(data.timeline);
  const [selected, setSelected] = useState('');
  const current = components.find((item) => item.fragment_id === selected)
    ?? components.find((item) => item.fragment_id === fragmentId)
    ?? components[0];
  if (!components.length) return <div className="flow-missing">此历史结果未保存拼接内部快照</div>;
  const duration = Math.max(1, Number(data.duration_seconds ?? 0) * 1000);
  return <div className="joined-assembly">
    <div className="joined-assembly-title"><strong>实际拼接时间轴</strong><span>{formatted(data.duration_seconds)}s · {formatted(data.note_count, 0)} notes</span></div>
    <svg viewBox="0 0 1000 84" role="img" aria-label="片段按选中顺序拼接，保留每段头尾空白">
      {components.map((item, index) => {
        const start = Number(item.joined_start_ms) / duration * 1000;
        const width = (Number(item.joined_end_ms) - Number(item.joined_start_ms)) / duration * 1000;
        const noteStart = Number(item.first_note_ms) / duration * 1000;
        const noteWidth = Math.max(0, (Number(item.last_note_ms) - Number(item.first_note_ms)) / duration * 1000);
        return <g key={String(item.fragment_id)} className={`assembly-piece ${current === item ? 'is-focused' : ''}`}><rect className="assembly-blank" x={start} y="12" width={Math.max(1, width)} height="44" rx="3" /><rect className="assembly-notes" x={noteStart} y="22" width={Math.max(1, noteWidth)} height="24" rx="2" /><line className="assembly-boundary" x1={start} x2={start} y1="8" y2="60" />{width > 18 && <text x={start + width / 2} y="76" textAnchor="middle">{index + 1}</text>}<title>#{index + 1} · {String(item.chart_name ?? '')} · 头空白 {formatted(item.leading_blank_ms)}ms · 尾空白 {formatted(item.trailing_blank_ms)}ms</title></g>;
      })}
    </svg>
    <div className="joined-piece-picker" aria-label="选择拼接片段">{components.map((item) => <button type="button" className={current === item ? 'active' : ''} key={String(item.fragment_id)} onClick={() => setSelected(String(item.fragment_id))}>#{String(item.index)}{item.fragment_id === fragmentId ? ' · 当前' : ''}</button>)}</div>
    {current && <article className="joined-piece-detail"><strong>{String(current.chart_name ?? current.replay_name ?? '')}</strong><div className="joined-time-transform"><div><span>源片段</span><b>{formatted(Number(current.source_start_ms) / 1000)}–{formatted(Number(current.source_end_ms) / 1000)}s</b></div><span>→</span><div><span>拼接后</span><b>{formatted(Number(current.joined_start_ms) / 1000)}–{formatted(Number(current.joined_end_ms) / 1000)}s</b></div></div><div className="flow-metrics"><div><span>保留头部空白</span><strong>{formatted(current.leading_blank_ms)}ms</strong></div><div><span>保留尾部空白</span><strong>{formatted(current.trailing_blank_ms)}ms</strong></div><div><span>原谱 OD</span><strong>{formatted(current.overall_difficulty)}</strong></div><div><span>OD 聚合权重</span><strong>{number(current.od_weight_fraction) === undefined ? '—' : `${formatted(Number(current.od_weight_fraction) * 100, 3)}%`}</strong></div></div></article>}
    <div className="joined-components-equation"><div><span>拼接难度</span><strong>{formatted(data.difficulty, 5)}</strong></div><span>＋ ACC 校准 →</span><div><span>拼接 ACC</span><strong>{number(data.accuracy_fraction) === undefined ? '—' : `${formatted(Number(data.accuracy_fraction) * 100, 4)}%`}</strong></div><span>→</span><div><span>最终分值</span><strong>{formatted(data.score, 5)}</strong></div></div>
    <div className="flow-module"><span>拼接 OD {formatted(data.overall_difficulty, 5)}</span><span>按{data.od_weight_by === 'duration' ? '时长' : '音符数'}加权</span><span>Miss {String(data.miss_window_ms)}ms</span>{number(data.tail_window_ms) !== undefined && <span>尾判 {String(data.tail_window_ms)}ms</span>}</div>
  </div>;
}
