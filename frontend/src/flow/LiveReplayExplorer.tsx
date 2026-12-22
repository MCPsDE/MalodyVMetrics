import { useEffect, useState } from 'react';
import { AlertCircle, ChevronDown, ChevronLeft, ChevronRight, FileAudio2, LoaderCircle, RefreshCw, Search } from 'lucide-react';
import { request } from '../api';
import type { JsonRecord } from '../types';
import ReplayStageRail from './ReplayStageRail';
import { formatted, record, rows } from './model';
import './live-replay-explorer.css';

const TERMINAL = new Set(['completed', 'complete', 'success', 'failed', 'error', 'cancelled', 'canceled']);
const PAGE_SIZE = 40;
const STATUS_LABELS: Record<string, string> = {
  processing: '处理中', aligned: '已对齐', completed: '已完成', rejected: '已排除', excluded: '已过滤',
};

function statusLabel(status: unknown): string {
  return STATUS_LABELS[String(status ?? '')] ?? String(status ?? '未知');
}

export default function LiveReplayExplorer({ jobId }: { jobId: string }) {
  const [open, setOpen] = useState(true);
  const [data, setData] = useState<JsonRecord | null>(null);
  const [selectedRef, setSelectedRef] = useState('');
  const [detail, setDetail] = useState<JsonRecord | null>(null);
  const [query, setQuery] = useState('');
  const [offset, setOffset] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [detailBusy, setDetailBusy] = useState(false);
  const [detailError, setDetailError] = useState('');
  const [detailRetry, setDetailRetry] = useState(0);

  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof window.setTimeout> | undefined;
    let controller: AbortController | undefined;
    const poll = async () => {
      controller = new AbortController();
      setBusy(true);
      try {
        const params = new URLSearchParams({ offset: String(offset), limit: String(PAGE_SIZE) });
        if (query.trim()) params.set('q', query.trim());
        const result = await request<JsonRecord>(
          `/jobs/${encodeURIComponent(jobId)}/flow?${params.toString()}`,
          { signal: controller.signal },
        );
        if (!active) return;
        setData(result);
        setError('');
        if (!TERMINAL.has(String(result.status).toLowerCase())) {
          timer = window.setTimeout(() => void poll(), 2500);
        }
      } catch (failure) {
        if (!active || controller?.signal.aborted) return;
        setError(failure instanceof Error ? failure.message : '回放处理记录读取失败');
        timer = window.setTimeout(() => void poll(), 4000);
      } finally {
        if (active) setBusy(false);
      }
    };
    if (open) void poll();
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
      controller?.abort();
    };
  }, [jobId, offset, open, query]);

  useEffect(() => {
    let active = true;
    if (!selectedRef) {
      setDetail(null);
      setDetailBusy(false);
      setDetailError('');
      return () => { active = false; };
    }
    const controller = new AbortController();
    setDetail(null);
    setDetailBusy(true);
    setDetailError('');
    request<JsonRecord>(
      `/jobs/${encodeURIComponent(jobId)}/replays/${encodeURIComponent(selectedRef)}/flow`,
      { signal: controller.signal },
    ).then((value) => {
      if (active) setDetail(value);
    }).catch((failure: unknown) => {
      if (active && !controller.signal.aborted) {
        setDetailError(failure instanceof Error ? failure.message : '该回放的阶段快照暂不可用');
      }
    }).finally(() => {
      if (active) setDetailBusy(false);
    });
    return () => { active = false; controller.abort(); };
  }, [jobId, selectedRef, detailRetry]);

  const items = rows(data?.items);
  const statusCounts = record(data?.status_counts);
  const total = Number(data?.total ?? 0);
  const selected = items.find((item) => item.replay_ref === selectedRef);

  return (
    <section className="live-replay-explorer" aria-busy={busy}>
      <button className="live-replay-heading" type="button" aria-expanded={open} onClick={() => setOpen((value) => !value)}>
        <span className="live-replay-heading-icon"><FileAudio2 size={19} aria-hidden="true" /></span>
        <span className="live-replay-heading-title">逐回放处理</span>
        <span className="live-replay-heading-count">{formatted(total, 0)} 份</span>
        {busy && <LoaderCircle className="spin" size={17} aria-label="正在更新" />}
        <ChevronDown className={open ? 'is-open' : ''} size={19} aria-hidden="true" />
      </button>
      {open && <div className="live-replay-body">
        {Object.keys(statusCounts).length > 0 && <div className="live-replay-statuses" aria-label="回放处理状态统计">
          {Object.entries(statusCounts).map(([status, count]) => <span key={status}><b>{formatted(count, 0)}</b>{statusLabel(status)}</span>)}
        </div>}
        <label className="live-replay-search"><Search size={17} aria-hidden="true" /><span className="sr-only">搜索回放</span><input value={query} onChange={(event) => { setQuery(event.target.value); setOffset(0); setSelectedRef(''); }} placeholder="搜索回放名、玩家或哈希" /></label>
        {error && <div className="flow-error" role="alert">{error}</div>}
        <ul className="live-replay-list" aria-label="最近处理的回放">
          {items.map((item) => {
            const replayRef = String(item.replay_ref ?? '');
            const status = String(item.status ?? '');
            const rejection = record(item.rejection);
            return <li key={replayRef}><button className={`live-replay-item ${selectedRef === replayRef ? 'is-selected' : ''}`} type="button" aria-pressed={selectedRef === replayRef} onClick={() => { setSelectedRef(replayRef); setError(''); }}>
              <span className={`live-replay-state is-${status}`}><i aria-hidden="true" />{statusLabel(status)}</span>
              <strong>{String(item.file_name ?? replayRef)}</strong>
              <span className="live-replay-item-meta">{String(item.player_name ?? '')}{item.segment_count !== undefined ? ` · ${formatted(item.segment_count, 0)} 片段` : ''}{item.selected_count !== undefined ? ` · 入选 ${formatted(item.selected_count, 0)}` : ''}</span>
              {typeof rejection.reason === 'string' && <span className="live-replay-rejection">{rejection.reason}</span>}
            </button></li>;
          })}
          {!items.length && <li className="live-replay-empty">{busy ? '正在读取回放记录…' : '尚无已写入的回放快照'}</li>}
        </ul>
        {total > PAGE_SIZE && <div className="live-replay-pagination">
          <button type="button" className="button button-quiet button-small" disabled={!offset || busy} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}><ChevronLeft size={15} />较新</button>
          <span>{formatted(offset + 1, 0)}–{formatted(Math.min(offset + PAGE_SIZE, total), 0)} / {formatted(total, 0)}</span>
          <button type="button" className="button button-quiet button-small" disabled={offset + PAGE_SIZE >= total || busy} onClick={() => setOffset(offset + PAGE_SIZE)}>较早<ChevronRight size={15} /></button>
        </div>}
          {selected && <div className="live-replay-detail">
          <header><div><strong>{String(selected.file_name ?? '回放阶段快照')}</strong><span>{statusLabel(selected.status)}</span></div><button className="button button-quiet button-small" type="button" onClick={() => setSelectedRef('')}>收起</button></header>
          {detailBusy && <div className="live-replay-detail-loading" aria-live="polite"><LoaderCircle className="spin" size={18} />读取各阶段图形快照…</div>}
          {!detailBusy && detailError && <div className="flow-error" role="alert"><AlertCircle size={18} /><span>{detailError}</span><button className="button button-quiet button-small" type="button" onClick={() => setDetailRetry((value) => value + 1)}><RefreshCw size={14} />重试</button></div>}
          {!detailBusy && !detailError && detail && <ReplayStageRail replay={record(detail.replay)} nodes={rows(detail.nodes)} dimensions={record(detail.dimensions)} />}
        </div>}
      </div>}
    </section>
  );
}
