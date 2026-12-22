import { useEffect, useRef, useState } from 'react';
import { ArrowRight, ChevronDown, ChevronLeft, ChevronRight, GitBranch, LoaderCircle, Search, X } from 'lucide-react';
import { request } from '../api';
import type { JsonRecord } from '../types';
import PipelineDetail from './PipelineDetail';
import ReplayStageRail from './ReplayStageRail';
import WorkflowGraph from './WorkflowGraph';
import { formatted, record, rows } from './model';

type Props = { analysisId: string; embedded?: boolean };
const STATUS_LABELS: Record<string, string> = {
  completed: '已完成', rejected: '失败', excluded: '排除', saved: '历史快照', aligned: '已对齐',
};

function ReplaySteps({ analysisId, sha }: { analysisId: string; sha: string }) {
  const [data, setData] = useState<JsonRecord | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    setData(null); setError('');
    request<JsonRecord>(`/analyses/${encodeURIComponent(analysisId)}/replays/${encodeURIComponent(sha)}/flow`)
      .then((value) => { if (active) setData(value); })
      .catch((failure: unknown) => { if (active) setError(failure instanceof Error ? failure.message : '流程读取失败'); });
    return () => { active = false; };
  }, [analysisId, sha]);
  if (!data) return <div className="flow-loading">{error || <LoaderCircle className="spin" size={20} />}</div>;
  const replay = record(data.replay);
  const rejection = record(replay.rejection);
  const nodes = rows(data.nodes);
  return <div className="replay-steps" aria-label="回放实际处理历史">
    {typeof rejection.reason === 'string' && rejection.reason.length > 0 && <div className="flow-error" role="alert">{rejection.reason}</div>}
    <ReplayStageRail replay={replay} nodes={nodes} dimensions={record(data.dimensions)} />
  </div>;
}

export default function AnalysisFlowWorkspace({ analysisId, embedded = false }: Props) {
  const [open, setOpen] = useState(embedded);
  const [data, setData] = useState<JsonRecord | null>(null);
  const [selected, setSelected] = useState<JsonRecord | null>(null);
  const dialogRef = useRef<HTMLElement>(null);
  const modalOpener = useRef<HTMLElement | null>(null);
  const [query, setQuery] = useState('');
  const [offset, setOffset] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => { setData(null); setSelected(null); setOffset(0); setBusy(false); setError(''); }, [analysisId]);
  useEffect(() => {
    if (!open) { setBusy(false); return; }
    let active = true;
    setBusy(true); setError('');
    const timer = window.setTimeout(() => {
      request<JsonRecord>(`/analyses/${encodeURIComponent(analysisId)}/flow?offset=${offset}&limit=40&q=${encodeURIComponent(query)}`)
        .then((value) => { if (active) setData(value); })
        .catch((failure: unknown) => { if (active) setError(failure instanceof Error ? failure.message : '数据流读取失败'); })
        .finally(() => { if (active) setBusy(false); });
    }, query ? 200 : 0);
    return () => { active = false; window.clearTimeout(timer); };
  }, [analysisId, open, offset, query]);
  useEffect(() => {
    if (!selected) return;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const dialog = dialogRef.current;
    const selector = 'button:not(:disabled),a[href],input:not(:disabled),select:not(:disabled),textarea:not(:disabled),summary,[tabindex="0"]';
    dialog?.querySelector<HTMLElement>(selector)?.focus({ preventScroll: true });
    const listener = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        setSelected(null);
        return;
      }
      if (event.key !== 'Tab' || !dialog) return;
      const controls = [...dialog.querySelectorAll<HTMLElement>(selector)].filter((element) => element.getClientRects().length > 0);
      if (!controls.length) return;
      const first = controls[0];
      const last = controls[controls.length - 1];
      if (event.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || !dialog.contains(document.activeElement))) {
        event.preventDefault(); first.focus();
      }
    };
    window.addEventListener('keydown', listener);
    return () => {
      window.removeEventListener('keydown', listener);
      const opener = modalOpener.current;
      if (opener?.isConnected) opener.focus({ preventScroll: true });
      else if (previous?.isConnected) previous.focus({ preventScroll: true });
    };
  }, [selected]);
  const items = rows(data?.items);
  const hasWorkflow = rows(record(data?.workflow).stages).length > 0;
  return <section className="surface analysis-flow-workspace" aria-busy={busy}>
    {embedded
      ? <header className="analysis-flow-heading"><div className="section-icon"><GitBranch size={20} /></div><h2>数据加工流程</h2></header>
      : <button type="button" className={`analysis-flow-heading ${open ? 'is-open' : ''}`} onClick={() => setOpen(!open)} aria-expanded={open}><div className="section-icon"><GitBranch size={20} /></div><h2>数据加工流程</h2><ChevronDown className={open ? 'rotate' : ''} size={20} /></button>}
    {open && <div className="analysis-flow-content">{busy && !data ? <div className="flow-loading" role="status"><LoaderCircle className="spin" size={21} />正在读取回放处理记录…</div> : <>
      {data && (hasWorkflow
        ? <WorkflowGraph workflow={record(data.workflow)} />
        : <div className="flow-empty-inline">此分析没有保存整体阶段快照；下方仍可查看逐回放处理结果。</div>)}
      <div className="flow-status-counters" role="group" aria-label="回放状态统计">{Object.entries(record(data?.status_counts)).map(([status, count]) => <div key={status}><strong>{String(count)}</strong><span>{STATUS_LABELS[status] ?? status}</span></div>)}</div>
      <div className="flow-table-toolbar"><label className="glass-search"><Search size={16} /><input aria-label="搜索回放" value={query} onChange={(event) => { setQuery(event.target.value); setOffset(0); }} placeholder="按回放名或哈希搜索" /></label><span>{formatted(data?.total, 0)} 份回放</span>{busy && <LoaderCircle className="spin" size={17} role="status" aria-label="正在加载回放" />}</div>
      {error && <div className="flow-error" role="alert">{error}</div>}
      <div className="flow-replay-table" role="region" aria-label="回放处理记录" tabIndex={0}><table aria-label="回放处理记录"><thead><tr><th scope="col">原始回放</th><th scope="col">处理状态</th><th scope="col">有效片段</th><th scope="col">入选片段</th><th scope="col">详情</th></tr></thead><tbody>{items.length ? items.map((item) => <tr key={String(item.replay_sha256)}><td><strong>{String(item.file_name ?? item.replay_sha256)}</strong><span>{String(item.player_name ?? '')}</span></td><td><span className={`flow-status is-${String(item.status)}`}>{STATUS_LABELS[String(item.status)] ?? String(item.status)}</span></td><td>{formatted(item.segment_count, 0)}</td><td>{formatted(item.selected_count, 0)}</td><td><button className="button button-quiet button-small" type="button" onClick={(event) => { modalOpener.current = event.currentTarget; setSelected(item); }}>查看过程 <ArrowRight size={13} /></button></td></tr>) : <tr><td className="flow-replay-empty" colSpan={5}>{query ? '没有符合条件的回放' : '没有回放处理记录'}</td></tr>}</tbody></table></div>
      <div className="flow-pagination"><button className="button button-quiet button-small" aria-label="上一页回放" disabled={!offset || busy} type="button" onClick={() => setOffset(Math.max(0, offset - 40))}><ChevronLeft size={15} />上一页</button><span>{Math.floor(offset / 40) + 1} / {Math.max(1, Math.ceil(Number(data?.total ?? 0) / 40))}</span><button className="button button-quiet button-small" aria-label="下一页回放" disabled={offset + 40 >= Number(data?.total ?? 0) || busy} type="button" onClick={() => setOffset(offset + 40)}>下一页<ChevronRight size={15} /></button></div>
    </>}</div>}
    {selected && <div className="flow-modal-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) setSelected(null); }}><section ref={dialogRef} className="flow-modal" role="dialog" aria-modal="true" aria-label="回放加工流程" tabIndex={-1}><header><strong>{String(selected.file_name ?? '回放加工流程')}</strong><button type="button" className="icon-button" onClick={() => setSelected(null)} aria-label="关闭流程"><X size={19} /></button></header>{typeof selected.segment_id === 'string' ? <PipelineDetail analysisId={analysisId} segmentId={selected.segment_id} /> : <ReplaySteps analysisId={analysisId} sha={String(selected.replay_sha256)} />}</section></div>}
  </section>;
}
