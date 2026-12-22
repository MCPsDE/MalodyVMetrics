import { useEffect, useState } from 'react';
import { ChevronLeft, ChevronRight, LoaderCircle } from 'lucide-react';
import { request } from '../api';
import type { JsonRecord } from '../types';
import { formatted, rows } from './model';

type Props = {
  analysisId: string;
  dimensionId: string;
  segmentId: string;
  bucket: string;
  windowMs: number;
  rank?: number;
};

export default function BudgetRanking(props: Props) {
  const focusedOffset = Math.floor(Math.max(0, (props.rank ?? 1) - 1) / 40) * 40;
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(focusedOffset);
  const [data, setData] = useState<JsonRecord | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => { setOffset(focusedOffset); setData(null); }, [props.analysisId, props.dimensionId, props.segmentId, props.bucket, props.windowMs, focusedOffset]);
  useEffect(() => {
    if (!open) return;
    let active = true;
    setBusy(true); setError('');
    request<JsonRecord>(
      `/analyses/${encodeURIComponent(props.analysisId)}/dimensions/${encodeURIComponent(props.dimensionId)}/selection?bucket=${encodeURIComponent(props.bucket)}&window_ms=${props.windowMs}&offset=${offset}&limit=40`,
    ).then((value) => { if (active) setData(value); })
      .catch((failure: unknown) => { if (active) setError(failure instanceof Error ? failure.message : '候选排序读取失败'); })
      .finally(() => { if (active) setBusy(false); });
    return () => { active = false; };
  }, [props.analysisId, props.dimensionId, props.bucket, props.windowMs, offset, open]);
  const candidates = rows(data?.items);
  return <details className="budget-ranking" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>展开该桶全部候选与实际截断位置</summary>
    {open && <>
      <div className="budget-funnel">{[
        ['候选', data?.candidate_segments], ['ACC 合格', data?.eligible_segments],
        ['预算入选', data?.selected_segments], ['ACC 不足', data?.rejected_low_accuracy],
      ].map(([name, value]) => <div key={String(name)}><span>{String(name)}</span><strong>{formatted(value, 0)}</strong></div>)}</div>
      {error && <div className="flow-error">{error}</div>}
      <div className="flow-replay-table"><table><thead><tr><th>难度排序</th><th>谱面 / 回放</th><th>难度</th><th>ACC</th><th>片段时长</th><th>累计时长</th><th>入选状态</th></tr></thead><tbody>{candidates.map((candidate) => <tr key={String(candidate.segment_id)} className={candidate.segment_id === props.segmentId ? 'is-focused-candidate' : ''}><td>#{formatted(candidate.difficulty_rank, 0)}</td><td><strong>{String(candidate.chart_name ?? '')}</strong><span>{String(candidate.replay_name ?? '')}</span></td><td>{formatted(candidate.difficulty)}</td><td>{typeof candidate.accuracy === 'number' ? `${formatted(candidate.accuracy * 100)}%` : '—'}</td><td>{formatted(candidate.duration_seconds)}s</td><td>{candidate.selected ? `${formatted(candidate.cumulative_seconds_after)}s` : '—'}</td><td><span className={`flow-status ${candidate.selected ? 'is-completed' : 'is-excluded'}`}>{candidate.selected ? '入选' : '预算外'}{candidate.segment_id === props.segmentId ? ' · 当前片段' : ''}</span></td></tr>)}</tbody></table></div>
      <div className="flow-pagination"><button type="button" className="button button-quiet button-small" disabled={!offset || busy} onClick={() => setOffset(Math.max(0, offset - 40))}><ChevronLeft size={14} />上一页</button><span>{Math.floor(offset / 40) + 1} / {Math.max(1, Math.ceil(Number(data?.total ?? 0) / 40))}</span><button type="button" className="button button-quiet button-small" disabled={offset + 40 >= Number(data?.total ?? 0) || busy} onClick={() => setOffset(offset + 40)}>下一页<ChevronRight size={14} /></button>{busy && <LoaderCircle className="spin" size={15} />}</div>
    </>}
  </details>;
}
