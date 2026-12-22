import { useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import { ArrowDownUp, CircleDot, Copy, FileStack, Info, LoaderCircle, LockKeyhole, Search, ShieldAlert, X } from 'lucide-react';
import { addReplayBlacklist, getSegmentLifecycle, removeReplayBlacklist } from './api';
import type { DimensionRecord, SegmentLifecycle, SegmentRecord, SegmentSortDirection, SegmentSortKey } from './types';
import PipelineDetail from './flow/PipelineDetail';
import { ChartBlacklistAction } from './exclusions/ExclusionManager';
import useDialogFocus from './flow/useDialogFocus';

type SegmentExplorerProps = {
  segments: SegmentRecord[];
  dimensions: DimensionRecord[];
  search: string;
  onSearchChange: (value: string) => void;
  selectedSegmentId: string;
  onSelectSegment: (segmentId: string) => void;
  sortKey: SegmentSortKey;
  sortDirection: SegmentSortDirection;
  onSortChange: (sortKey: SegmentSortKey) => void;
  offset: number;
  pageSize: number;
  onPageChange: (offset: number) => void;
  onReplayTarget: (replayId: string, replayName: string) => void;
  currentReplayTarget: { id: string; name: string } | null;
  isExample: boolean;
  analysisId: string;
  selectedFusion?: string;
  totalCount?: number | null;
  hasMore?: boolean;
  loadingMore?: boolean;
  loadError?: boolean;
};

type SortKey = keyof SegmentRecord;

function format(value: number | undefined, digits = 2): string {
  return value === undefined || !Number.isFinite(value) ? '—' : value.toFixed(digits);
}

function scopeLabel(scope: string): string {
  return scope.toUpperCase() === 'LN' ? 'LN' : 'RC';
}

export default function SegmentExplorer(props: SegmentExplorerProps) {
  const [scrollTop, setScrollTop] = useState(0);
  const [mobileLayout, setMobileLayout] = useState(() => window.matchMedia('(max-width: 760px)').matches);
  const [copied, setCopied] = useState(false);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const dialogRef = useRef<HTMLElement>(null);
  useDialogFocus(dialogRef, detailsOpen);
  const [lifecycle, setLifecycle] = useState<SegmentLifecycle | null>(null);
  const [lifecycleError, setLifecycleError] = useState('');
  const [blacklistBusy, setBlacklistBusy] = useState(false);
  const [blacklistReason, setBlacklistReason] = useState('');
  const [blacklistError, setBlacklistError] = useState('');
  const [blacklistRefreshError, setBlacklistRefreshError] = useState('');
  const [lifecycleLoading, setLifecycleLoading] = useState(false);
  const scrollRef = useRef<HTMLDivElement>(null);
  const scrollFrame = useRef<number | null>(null);
  const rowHeight = mobileLayout ? 344 : 72;
  const headerHeight = mobileLayout ? 0 : 58;
  const viewportHeight = mobileLayout ? Math.max(360, Math.min(560, Math.round(window.innerHeight * .68))) : Math.max(600, Math.min(840, Math.round(window.innerHeight * .72)));
  const sorted = props.segments;
  const maxScrollTop = Math.max(0, headerHeight + sorted.length * rowHeight - viewportHeight);
  const start = Math.max(0, Math.floor(Math.max(0, Math.min(scrollTop, maxScrollTop) - headerHeight) / rowHeight) - 2);
  const visibleCount = Math.ceil(viewportHeight / rowHeight) + 4;
  const visible = sorted.slice(start, start + visibleCount);
  const selected = useMemo(
    () => props.segments.find((segment) => segment.id === props.selectedSegmentId) ?? sorted[0],
    [props.segments, props.selectedSegmentId, sorted],
  );
  const dimensionCount = useMemo(() => new Set(props.segments.map((segment) => segment.dimension_id ?? segment.category)).size, [props.segments]);

  useEffect(() => {
    const media = window.matchMedia('(max-width: 760px)');
    const updateLayout = () => setMobileLayout(media.matches);
    media.addEventListener('change', updateLayout);
    return () => media.removeEventListener('change', updateLayout);
  }, []);

  useEffect(() => {
    setScrollTop(0);
    if (scrollRef.current) scrollRef.current.scrollTop = 0;
  }, [props.search, props.sortKey, props.sortDirection, mobileLayout, props.offset]);

  useEffect(() => () => {
    if (scrollFrame.current !== null) window.cancelAnimationFrame(scrollFrame.current);
  }, []);

  useEffect(() => {
    if (!detailsOpen) return;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setDetailsOpen(false);
    };
    window.addEventListener('keydown', closeOnEscape);
    return () => window.removeEventListener('keydown', closeOnEscape);
  }, [detailsOpen]);

  useEffect(() => {
    if (!detailsOpen || !selected || !props.analysisId || props.isExample) {
      setLifecycle(null);
      setLifecycleError('');
      setLifecycleLoading(false);
      return;
    }
    let active = true;
    setLifecycle(null);
    setLifecycleError('');
    setLifecycleLoading(true);
    getSegmentLifecycle(props.analysisId, selected.id)
      .then((result) => active && setLifecycle(result))
      .catch((error: unknown) => active && setLifecycleError(error instanceof Error ? error.message : '片段追溯信息暂时无法读取。'))
      .finally(() => active && setLifecycleLoading(false));
    return () => { active = false; };
  }, [detailsOpen, props.analysisId, props.isExample, selected?.id]);

  function sortBy(key: SortKey) {
    props.onSortChange(key as SegmentSortKey);
  }

  async function copyReplayPath() {
    if (!replayPath) return;
    try {
      await navigator.clipboard.writeText(replayPath);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  }

  async function toggleBlacklist() {
    const replaySha256 = lifecycle?.replay_sha256;
    if (!selected || !replaySha256) return;
    setBlacklistBusy(true);
    setBlacklistError('');
    setBlacklistRefreshError('');
    const wasBlocked = lifecycle.blacklist.blocked;
    const reason = blacklistReason.trim() || '用户手动标记为非计分成绩';
    let saved = false;
    try {
      if (wasBlocked) {
        await removeReplayBlacklist(replaySha256);
      } else {
        await addReplayBlacklist(replaySha256, reason, selected.replay_name);
        setBlacklistReason(reason);
      }
      setLifecycle((current) => current ? {
        ...current,
        blacklist: {
          ...current.blacklist,
          blocked: !wasBlocked,
          reason: wasBlocked ? null : reason,
          affects_existing_analysis: false,
        },
      } : current);
      saved = true;
    } catch (error) {
      setBlacklistError(error instanceof Error ? error.message : '黑名单操作失败。');
    } finally {
      setBlacklistBusy(false);
    }
    if (!saved) return;
    try {
      const updated = await getSegmentLifecycle(props.analysisId, selected.id);
      setLifecycle(updated);
    } catch {
      setBlacklistRefreshError('黑名单操作已成功保存；状态刷新失败，当前显示已确认的操作结果。');
    }
  }

  function chooseReplay(segment: SegmentRecord, openDetails = true) {
    props.onSelectSegment(segment.id);
    const replayId = segment.replay_id || segment.replay_name;
    const replayName = segment.replay_name || '回放名称未知';
    props.onReplayTarget(replayId, replayName);
    if (openDetails) setDetailsOpen(true);
  }

  function SortHeader({ field, children }: { field: SortKey; children: string }) {
    return <th scope="col" aria-sort={props.sortKey === field ? props.sortDirection === 'asc' ? 'ascending' : 'descending' : 'none'}><button type="button" onClick={() => sortBy(field)}>{children}<ArrowDownUp size={13} /></button></th>;
  }

  const lifecycleByStage = new Map((lifecycle?.nodes ?? []).map((node) => [node.stage, node]));
  const replaySource = lifecycleByStage.get('replay_source');
  const chartSource = lifecycleByStage.get('chart_source');
  const replayPathValue = typeof replaySource?.data?.replay_path === 'string' ? replaySource.data.replay_path : selected?.replay_id;
  const replayPath = !props.isExample && typeof replayPathValue === 'string' && /^(?:[a-zA-Z]:[\\/]|\\\\|\/)/.test(replayPathValue)
    ? replayPathValue
    : '';
  const replayName = typeof replaySource?.data?.replay_name === 'string' ? replaySource.data.replay_name : selected?.replay_name;
  const chartName = typeof chartSource?.data?.chart_name === 'string' ? chartSource.data.chart_name : selected?.chart_name;
  const activeReplayMatches = Boolean(selected && props.currentReplayTarget?.id === (selected.replay_id || selected.replay_name));

  return (
    <div className="segment-explorer">
      <section className="segment-best-list" aria-labelledby="segment-best-list-title">
        <header className="segment-section-header">
          <div>
            <h3 id="segment-best-list-title">Best List</h3>
          </div>
          <span className="segment-count">
            {props.totalCount !== null && props.totalCount !== undefined
              ? `${props.totalCount.toLocaleString()} 条`
              : `已载入 ${(props.offset + props.segments.length).toLocaleString()}${props.hasMore ? '+' : ''} 条`}
          </span>
        </header>
        <div className="segment-list-toolbar table-toolbar">
          <label className="segment-search">
            <Search size={16} aria-hidden="true" />
            <span className="sr-only">搜索类别、回放或谱面</span>
            <input value={props.search} onChange={(event) => props.onSearchChange(event.target.value)} placeholder="搜索类别、回放、谱面…" />
          </label>
          <div className="segment-list-tools">
            <span>{dimensionCount.toLocaleString()} 个维度</span>
            {mobileLayout && <div className="mobile-segment-sort">
              <label className="sr-only" htmlFor="mobile-segment-sort">片段排序字段</label>
              <select id="mobile-segment-sort" value={props.sortKey} onChange={(event) => sortBy(event.target.value as SortKey)}>
                <option value="score">按片段值</option>
                <option value="difficulty">按难度</option>
                <option value="accuracy">按 ACC</option>
                <option value="duration_seconds">按时长</option>
                <option value="category">按分类</option>
              </select>
              <button type="button" className="icon-button" aria-label={props.sortDirection === 'asc' ? '切换为降序' : '切换为升序'} onClick={() => props.onSortChange(props.sortKey)}><ArrowDownUp size={18} /></button>
            </div>}
          </div>
        </div>
        {props.loadingMore && (
          <div className="segment-list-status" role="status" aria-live="polite" aria-atomic="true">
            <LoaderCircle className="spin" size={16} aria-hidden="true" />正在读取片段列表…
          </div>
        )}
        {props.loadError && (
          <div className="segment-list-status" role="status" aria-live="polite" aria-atomic="true">读取失败。调整搜索或筛选后重试。</div>
        )}
        {!sorted.length && !props.loadingMore && !props.loadError && (
          <div className="segment-explorer-empty">
            <FileStack size={26} aria-hidden="true" />
            <strong>当前筛选下没有片段</strong>
            <span>调整范围、时长、ACC 或判定窗口后查看记录。</span>
          </div>
        )}
        {sorted.length > 0 && <div ref={scrollRef} className={`segment-best-scroll ${mobileLayout ? 'is-mobile-list' : ''}`} role="region" aria-label="片段榜单" aria-busy={Boolean(props.loadingMore)} tabIndex={0} style={{ height: viewportHeight, '--segment-row-height': `${rowHeight}px`, '--segment-header-height': `${headerHeight}px` } as CSSProperties} onScroll={(event) => {
          const nextScrollTop = event.currentTarget.scrollTop;
          if (scrollFrame.current !== null) return;
          scrollFrame.current = window.requestAnimationFrame(() => {
            scrollFrame.current = null;
            setScrollTop(scrollRef.current?.scrollTop ?? nextScrollTop);
          });
        }}>
          <table className={`segment-table segment-best-table ${mobileLayout ? 'is-mobile-list' : ''}`} aria-label="玩家片段 Best List" aria-rowcount={(props.totalCount ?? sorted.length) + 1}>
            <caption className="sr-only">玩家片段成绩、时长、入选预算与来源回放谱面</caption>
            <thead><tr>
              <SortHeader field="category">分类</SortHeader>
              <SortHeader field="scope">类型</SortHeader>
              <SortHeader field="difficulty">难度</SortHeader>
              <SortHeader field="accuracy">ACC</SortHeader>
              <SortHeader field="score">片段融合值</SortHeader>
              <SortHeader field="duration_seconds">时长</SortHeader>
              <SortHeader field="window_ms">窗口</SortHeader>
              <th scope="col">预算状态</th>
              <th scope="col">回放 / 谱面</th>
            </tr></thead>
            <tbody>
              {start > 0 && <tr className="virtual-spacer" aria-hidden="true"><td colSpan={9} style={{ height: start * rowHeight }} /></tr>}
              {visible.map((segment, index) => (
                <tr
                  key={segment.id}
                  className={segment.id === selected?.id ? 'segment-selected-row' : ''}
                  aria-rowindex={props.offset + start + index + 2}
                  aria-label={`查看 ${segment.category} 片段详情，回放：${segment.replay_name || '回放名称未知'}`}
                  tabIndex={0}
                  onClick={(event) => {
                    if (event.target instanceof Element && event.target.closest('button, a, input, select, textarea, summary')) return;
                    chooseReplay(segment);
                  }}
                  onKeyDown={(event) => {
                    if (event.target !== event.currentTarget || (event.key !== 'Enter' && event.key !== ' ')) return;
                    event.preventDefault();
                    chooseReplay(segment);
                  }}
                >
                  <td data-label="分类"><div className="segment-category-cell"><span className="segment-rank">#{(props.offset + start + index + 1).toLocaleString()}</span><button className="segment-select-button" type="button" title={segment.category} aria-label={`查看 ${segment.category} 片段详情并选择回放：${segment.replay_name || '回放名称未知'}`} aria-pressed={segment.id === selected.id} onClick={() => chooseReplay(segment)}><CircleDot size={15} aria-hidden="true" /><span>{segment.category}</span></button></div></td>
                  <td data-label="类型"><span className={`scope-tag ${segment.scope.toLowerCase()}`}>{scopeLabel(segment.scope)}</span></td>
                  <td data-label="难度">{format(segment.difficulty)}</td>
                  <td data-label="准确率"><span className="acc-value">{format(segment.accuracy, 1)}%</span></td>
                  <td data-label="片段值"><strong className="segment-score-value">{format(segment.score)}</strong></td>
                  <td data-label="时长">{format(segment.duration_seconds, 1)}s</td>
                  <td data-label="判定窗口"><span className="window-tag">{segment.window_ms}ms</span></td>
                  <td data-label="入选桶"><span className={`selection-tag ${segment.selected_for_budgets?.length ? 'selected' : ''}`}>{segment.selected_for_budgets?.length ? segment.selected_for_budgets.map((budget) => budget === 'burst' ? '爆发' : budget === 'regular' ? '常规' : budget === 'endurance' ? '耐力' : budget).join(' / ') : '未入选'}</span></td>
                  <td data-label="回放与谱面"><span className="table-file-cell"><span className="segment-file-name" title={segment.replay_name}>{segment.replay_name || '—'}</span><span className="segment-file-chart" title={segment.chart_name}>{segment.chart_name || '—'}</span></span></td>
                </tr>
              ))}
              {Math.max(0, (sorted.length - start - visible.length) * rowHeight) > 0 && <tr className="virtual-spacer" aria-hidden="true"><td colSpan={9} style={{ height: Math.max(0, (sorted.length - start - visible.length) * rowHeight) }} /></tr>}
            </tbody>
          </table>
        </div>
        }
        {((props.totalCount ?? 0) > 0 || props.segments.length > 0 || props.hasMore) && (
          <div className="segment-load-more">
            <span>
              {props.totalCount !== null && props.totalCount !== undefined
                ? `${props.totalCount.toLocaleString()} 条 · 第 ${Math.floor(props.offset / props.pageSize) + 1} / ${Math.max(1, Math.ceil(props.totalCount / props.pageSize))} 页`
                : `已载入 ${(props.offset + props.segments.length).toLocaleString()}${props.hasMore ? '+' : ''} 条 · 第 ${Math.floor(props.offset / props.pageSize) + 1} 页`}
            </span>
            <div className="segment-page-controls">
              <button type="button" className="button button-secondary button-small" disabled={props.loadingMore || props.offset === 0} onClick={() => props.onPageChange(Math.max(0, props.offset - props.pageSize))}>上一页</button>
              <button type="button" className="button button-secondary button-small" disabled={props.loadingMore || (props.hasMore !== undefined ? !props.hasMore : props.totalCount === null || props.totalCount === undefined || props.offset + props.pageSize >= props.totalCount)} onClick={() => props.onPageChange(props.offset + props.pageSize)}>{props.loadingMore ? '正在读取…' : '下一页'}</button>
            </div>
          </div>
        )}
      </section>

      {detailsOpen && selected && <div className="segment-drawer-backdrop" role="presentation" onMouseDown={(event) => event.target === event.currentTarget && setDetailsOpen(false)}>
      <aside ref={dialogRef} className="segment-lineage segment-lineage-drawer" role="dialog" aria-modal="true" aria-labelledby="segment-lineage-title" aria-describedby="segment-lineage-description">
        <header className="segment-section-header">
          <div>
            <h3 id="segment-lineage-title">{selected.category} / {format(selected.score, 4)}</h3>
          </div>
          <div className="lineage-heading-actions"><button className="lineage-close-button" type="button" aria-label="关闭片段详情" onClick={() => setDetailsOpen(false)}><X size={18} /></button></div>
        </header>

        <div className="segment-inspector-grid">
        <div className="segment-inspector-content">
          <div className="lineage-selection">
            <div className="lineage-selected-category"><span className={`scope-tag ${selected.scope.toLowerCase()}`}>{scopeLabel(selected.scope)}</span><strong>{selected.category}</strong></div>
            <p id="segment-lineage-description">{chartName || '谱面名称未知'} <span>·</span> {replayName || '回放名称未知'}</p>
            <dl className="lineage-overview">
              <div><dt>难度</dt><dd>{format(selected.difficulty)}</dd></div>
              <div><dt>ACC</dt><dd>{format(selected.accuracy, 2)}%</dd></div>
              <div><dt>片段时长</dt><dd>{format(selected.duration_seconds, 1)} s</dd></div>
              <div><dt>判定窗口</dt><dd>{selected.window_ms} ms</dd></div>
              <div><dt>预算状态</dt><dd>{selected.selected_for_budgets?.length ? selected.selected_for_budgets.map((budget) => budget === 'burst' ? '爆发' : budget === 'regular' ? '常规' : budget === 'endurance' ? '耐力' : budget).join(' / ') : '未入选'}</dd></div>
            </dl>
          </div>
          <details className="lineage-actions" open>
          <summary><ShieldAlert size={18} />回放与谱面操作</summary>
          <div className="lineage-actions-content">
          <div className="lineage-replay-control">
            <span><FileStack size={15} /> 当前操作回放{activeReplayMatches ? ' · 已选中' : ''}</span>
            <strong title={replayPath || replayName}>{replayName || '回放名称未知'}</strong>
            <button className="lineage-copy-button" type="button" onClick={() => {
              const replayId = selected.replay_id || selected.replay_name;
              const name = selected.replay_name || '回放名称未知';
              props.onReplayTarget(replayId, name);
            }}>{activeReplayMatches ? '已设为当前回放' : '设为当前操作回放'}</button>
            {replayPath ? <button className="lineage-copy-button" type="button" onClick={copyReplayPath}><Copy size={14} />{copied ? '已复制路径' : '复制回放路径'}</button> : <span className="lineage-action-note">{props.isExample ? '示例回放没有真实文件路径' : '没有可复制的绝对回放路径'}</span>}
          </div>
          {!props.isExample && lifecycle?.replay_sha256 && (
            <label className="lineage-blacklist-reason">黑名单原因
              <input value={blacklistReason} onChange={(event) => setBlacklistReason(event.target.value)} maxLength={500} placeholder="用户手动标记为非计分成绩" />
            </label>
          )}
          {props.isExample ? (
            <div className="lineage-api-status">示例数据不支持回放黑名单操作。</div>
          ) : lifecycle?.replay_sha256 ? (
            <button className={`lineage-blacklist-button ${lifecycle.blacklist.blocked ? 'is-blocked' : ''}`} type="button" disabled={blacklistBusy} onClick={toggleBlacklist}>
              <LockKeyhole size={16} />{blacklistBusy ? '正在保存…' : lifecycle.blacklist.blocked ? '从回放黑名单移除' : '将该回放加入黑名单'}
            </button>
          ) : (
            <div className={`lineage-api-status ${lifecycleError ? 'is-error' : ''}`}><ShieldAlert size={15} /><span>{lifecycleError || (lifecycleLoading ? '正在读取回放 SHA-256 与黑名单状态。' : lifecycle ? '当前分析未保存该回放 SHA-256，无法执行黑名单操作。' : '黑名单状态尚未读取。')}</span></div>
          )}
          {lifecycle?.blacklist.blocked && <div className="lineage-api-status is-blocked"><LockKeyhole size={15} /><span>仅排除后续分析，当前结果不变 · {lifecycle.blacklist.reason}</span></div>}
          {blacklistError && <div className="lineage-api-status is-error"><ShieldAlert size={15} /><span>{blacklistError}</span></div>}
          {blacklistRefreshError && <div className="lineage-api-status is-error"><Info size={15} /><span>{blacklistRefreshError}</span></div>}
          {!props.isExample && selected.chart_hash && <ChartBlacklistAction chartHash={selected.chart_hash} name={selected.chart_name} initiallyBlocked={Boolean(lifecycle?.chart_blacklist)} />}
          </div>
          </details>
          {props.isExample ? (
            <div className="lineage-api-status"><Info size={15} /><span>示例数据没有加工记录。</span></div>
          ) : lifecycleLoading ? (
            <div className="lineage-api-status">正在读取加工记录…</div>
          ) : lifecycleError ? (
            <div className="lineage-api-status is-error">{lifecycleError}</div>
          ) : lifecycle ? (
            <PipelineDetail analysisId={props.analysisId} segmentId={selected.id} initial={lifecycle} />
          ) : (
            <div className="lineage-api-status">尚无加工记录。</div>
          )}
        </div>
        </div>
      </aside>
      </div>}
    </div>
  );
}
