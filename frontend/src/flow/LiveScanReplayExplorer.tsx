import { useEffect, useId, useMemo, useState } from 'react';
import { AlertCircle, Check, ChevronLeft, ChevronRight, FileAudio2, LoaderCircle, Search } from 'lucide-react';
import { request } from '../api';
import type { ScanFile } from '../types';
import ScanParseDetail from './ScanParseDetail';
import './live-scan-replay-explorer.css';

const PAGE_SIZE = 40;
const POLL_INTERVAL_MS = 2500;
const RETRY_INTERVAL_MS = 5000;
const ACTIVE_STATES = new Set(['queued', 'pending', 'scanning', 'running', 'cancelling']);

type ScanFilesPage = {
  items: ScanFile[];
  total: number;
  offset: number;
  limit: number;
};

type RawScanFilesPage = {
  items?: unknown[];
  total?: number;
  offset?: number;
  limit?: number;
};

const STATUS_LABELS: Record<string, string> = {
  matched: '已匹配',
  processing: '处理中',
  pending: '待处理',
  rejected: '已排除',
  excluded: '已过滤',
  unmatched: '未匹配',
  completed: '已完成',
  failed: '失败',
  error: '错误',
};

function text(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function normalizeScanFile(value: unknown): ScanFile {
  const item = value && typeof value === 'object' ? value as Record<string, unknown> : {};
  const replayPath = text(item.replay_path) || text(item.replay);
  const chartPath = text(item.chart_path) || text(item.chart);
  return {
    replay_path: replayPath,
    replay_name: text(item.replay_name) || replayPath.split(/[\\/]/).pop(),
    chart_path: chartPath,
    chart_name: text(item.chart_name) || chartPath.split(/[\\/]/).pop(),
    player_name: text(item.player_name) || text(item.player),
    status: text(item.status),
    reason: text(item.reason) || text(item.exclusion_reason),
    format: text(item.format),
  };
}

async function fetchScanFiles(
  scanId: string,
  options: { offset: number; limit: number; query: string },
  signal: AbortSignal,
): Promise<ScanFilesPage> {
  const params = new URLSearchParams({
    offset: String(options.offset),
    limit: String(options.limit),
    q: options.query,
    legacy_only: 'false',
    newest_first: 'true',
  });
  const page = await request<RawScanFilesPage>(
    `/scans/${encodeURIComponent(scanId)}/files?${params.toString()}`,
    { signal },
  );
  const items = Array.isArray(page.items) ? page.items.map(normalizeScanFile) : [];
  return {
    items,
    total: typeof page.total === 'number' ? page.total : items.length,
    offset: typeof page.offset === 'number' ? page.offset : options.offset,
    limit: typeof page.limit === 'number' ? page.limit : options.limit,
  };
}

function formatCount(value: number): string {
  return value.toLocaleString('zh-CN');
}

function statusLabel(status: string): string {
  return STATUS_LABELS[status.toLowerCase()] ?? (status || '状态未知');
}

function isActive(status: string): boolean {
  return ACTIVE_STATES.has(status.toLowerCase());
}

export default function LiveScanReplayExplorer({ scanId, status }: { scanId: string; status: string }) {
  const searchId = useId();
  const [page, setPage] = useState<ScanFilesPage>({ items: [], total: 0, offset: 0, limit: PAGE_SIZE });
  const [searchInput, setSearchInput] = useState('');
  const [query, setQuery] = useState('');
  const [offset, setOffset] = useState(0);
  const [selectedPath, setSelectedPath] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const taskActive = isActive(status);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setQuery(searchInput.trim());
      setOffset(0);
      setSelectedPath('');
    }, 250);
    return () => window.clearTimeout(timer);
  }, [searchInput]);

  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof window.setTimeout> | undefined;
    let controller: AbortController | undefined;

    const loadPage = async () => {
      controller = new AbortController();
      setBusy(true);
      try {
        const nextPage = await fetchScanFiles(scanId, {
          offset,
          limit: PAGE_SIZE,
          query: query.trim(),
        }, controller.signal);
        if (!active) return;
        setPage(nextPage);
        setError('');
        if (taskActive) {
          timer = window.setTimeout(() => void loadPage(), POLL_INTERVAL_MS);
        }
      } catch (failure) {
        if (!active || controller.signal.aborted) return;
        setError(failure instanceof Error ? failure.message : '扫描文件读取失败');
        if (taskActive) {
          timer = window.setTimeout(() => void loadPage(), RETRY_INTERVAL_MS);
        }
      } finally {
        if (active) setBusy(false);
      }
    };

    void loadPage();
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
      controller?.abort();
    };
  }, [offset, query, scanId, taskActive]);

  const pageStatusCounts = useMemo(() => page.items.reduce<Record<string, number>>((counts, file) => {
    const status = file.status?.toLowerCase() || 'unknown';
    counts[status] = (counts[status] ?? 0) + 1;
    return counts;
  }, {}), [page.items]);

  const selectedFile = page.items.find((file) => file.replay_path === selectedPath);
  const pageCount = Math.max(1, Math.ceil(page.total / PAGE_SIZE));
  const currentPage = Math.min(pageCount, Math.floor(offset / PAGE_SIZE) + 1);

  return (
    <section className="live-scan-replay" aria-busy={busy}>
      <header className="live-scan-replay-header">
        <span className="live-scan-replay-icon"><FileAudio2 size={20} aria-hidden="true" /></span>
        <div className="live-scan-replay-heading">
          <h2>逐回放扫描</h2>
          <span className={`live-scan-replay-status is-${status.toLowerCase()}`}>
            <i aria-hidden="true" />{statusLabel(status)}
          </span>
        </div>
        <strong className="live-scan-replay-total">{formatCount(page.total)} 份</strong>
        {taskActive && <LoaderCircle className="live-scan-replay-spinner" size={18} aria-label="正在更新扫描记录" />}
      </header>

      <div className="live-scan-replay-toolbar">
        <label className="live-scan-replay-search" htmlFor={searchId}>
          <Search size={18} aria-hidden="true" />
          <span className="sr-only">搜索回放、玩家或谱面</span>
          <input
            id={searchId}
            type="search"
            value={searchInput}
            onChange={(event) => {
              setSearchInput(event.currentTarget.value);
            }}
            placeholder="搜索回放、玩家或谱面"
          />
        </label>
        <span className="live-scan-replay-page-total" aria-live="polite">
          {page.items.length ? `${formatCount(page.total)} 条结果` : busy ? '正在读取' : '暂无结果'}
        </span>
      </div>

      {Object.keys(pageStatusCounts).length > 0 && <div className="live-scan-replay-page-status" aria-label="当前页状态计数">
        <span>当前页</span>
        {Object.entries(pageStatusCounts).map(([status, count]) => <span key={status}>
          <b>{formatCount(count)}</b>{statusLabel(status)}
        </span>)}
      </div>}

      {error && <div className="live-scan-replay-error" role="alert"><AlertCircle size={18} />{error}</div>}

      <ul className="live-scan-replay-list" aria-label="扫描中的回放文件">
        {page.items.map((file, index) => {
          const path = file.replay_path ?? '';
          const isReplay = Boolean(path);
          const matched = file.status?.toLowerCase() === 'matched';
          const isSelected = path === selectedPath;
          return <li key={path || `${file.replay_name}-${offset + index}`}>
            <button
              className={`live-scan-replay-row${isSelected ? ' is-selected' : ''}`}
              type="button"
              aria-pressed={isSelected}
              disabled={!path}
              onClick={() => setSelectedPath(path)}
            >
              <span className={`live-scan-replay-row-status${matched ? ' is-matched' : ''}`}>
                {matched ? <Check size={17} aria-hidden="true" /> : <AlertCircle size={17} aria-hidden="true" />}
                {isReplay ? statusLabel(file.status || '') : '谱面文件'}
              </span>
              <span className="live-scan-replay-row-main">
                  <strong title={file.replay_name || file.chart_name || path}>{file.replay_name || file.chart_name || path || '未命名文件'}</strong>
                <span>{[file.player_name, file.chart_name].filter(Boolean).join(' · ') || file.reason || '谱面尚未匹配'}</span>
              </span>
              {file.reason && file.chart_name && <span className="live-scan-replay-row-reason">{file.reason}</span>}
            </button>
          </li>;
        })}
        {!page.items.length && <li className="live-scan-replay-empty">
          {busy ? '正在载入扫描记录…' : query ? '没有符合搜索条件的回放' : '此任务尚无回放记录'}
        </li>}
      </ul>

      <nav className="live-scan-replay-pagination" aria-label="回放分页">
        <button type="button" disabled={offset === 0 || busy} onClick={() => { setSelectedPath(''); setOffset((value) => Math.max(0, value - PAGE_SIZE)); }}>
          <ChevronLeft size={17} aria-hidden="true" />上一页
        </button>
        <span>第 {formatCount(currentPage)} / {formatCount(pageCount)} 页</span>
        <button type="button" disabled={offset + PAGE_SIZE >= page.total || busy} onClick={() => { setSelectedPath(''); setOffset((value) => value + PAGE_SIZE); }}>
          下一页<ChevronRight size={17} aria-hidden="true" />
        </button>
      </nav>

      {selectedFile?.replay_path && <ScanParseDetail
        scanId={scanId}
        path={selectedFile.replay_path}
        onClose={() => setSelectedPath('')}
      />}
    </section>
  );
}
