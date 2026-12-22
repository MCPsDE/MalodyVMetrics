import {
  Activity,
  AlertCircle,
  Database,
  FileCheck2,
  LoaderCircle,
  RefreshCw,
  Target,
  Trash2,
  Users,
} from 'lucide-react';
import { formatCount } from '../resultViewUtils';
import type { AnalysisHistoryPage } from '../types';
import { InlineError } from './WorkspacePrimitives';
import { formatNumber, normalizePercent, objectOf } from './workspaceViewUtils';

export type AnalysisHistoryWorkspaceProps = {
  data: AnalysisHistoryPage | null;
  busy: boolean;
  error: string;
  offset: number;
  onOffsetChange: (offset: number) => void;
  onRefresh: () => void;
  onOpen: (analysisId: string) => void;
  onDelete: (analysisId: string) => void;
};

export function AnalysisHistoryWorkspace(props: AnalysisHistoryWorkspaceProps) {
  const totalPages = props.data ? Math.max(1, Math.ceil(props.data.total / props.data.limit)) : 1;
  const currentPage = props.data ? Math.floor(props.data.offset / props.data.limit) : 0;
  return (
    <section className="surface history-surface">
      <div className="history-heading">
        <div>
          <h2>已保存的分析</h2>
          <p>结果和配置快照保存在本机；打开历史项会恢复完整图表与片段明细。</p>
        </div>
        <button className="button button-secondary" type="button" onClick={props.onRefresh} disabled={props.busy}>
          <RefreshCw size={15} /> 刷新历史
        </button>
      </div>
      {props.error && <InlineError>{props.error}</InlineError>}
      {props.busy && <div className="history-loading"><LoaderCircle className="spin" size={17} /> 正在读取本地分析记录…</div>}
      {!props.busy && props.data?.total === 0 && (
        <div className="history-empty">
          <Database size={24} />
          <strong>还没有保存的分析</strong>
          <span>完成一次玩家分析后，结果会出现在这里。</span>
        </div>
      )}
      {!props.busy && props.data && props.data.total > 0 && props.data.items.length === 0 && (
        <div className="history-empty">
          <AlertCircle size={22} />
          <strong>这一页已没有记录</strong>
          <span>可能有记录被删除；刷新或返回上一页继续浏览。</span>
          <button className="button button-quiet button-small" type="button" onClick={() => props.onOffsetChange(Math.max(0, props.offset - props.data!.limit))}>返回上一页</button>
        </div>
      )}
      {!props.busy && props.data?.items.length ? (
        <>
          <div className="history-list">
            {props.data.items.map((item) => {
              const snapshot = item.configuration_snapshot;
              const sources = Array.isArray(snapshot.source_types)
                ? snapshot.source_types.filter((source): source is string => typeof source === 'string')
                : [];
              const sourceRules = objectOf(snapshot.source_rules);
              const rules = Object.entries(sourceRules).map(([source, rawRule]) => {
                const rule = objectOf(rawRule);
                const sourceName = source === 'malody' ? 'MalodyV' : source === 'osu' ? 'osu!mania' : source;
                const version = typeof rule.timing_delta_rule === 'string' ? rule.timing_delta_rule : 'custom';
                return `${sourceName} ${version}`;
              });
              const label = typeof snapshot.label === 'string' ? snapshot.label : '初版分析配置';
              const coverage = normalizePercent(item.summary.coverage);
              return (
                <article className="history-card" key={item.analysis_id}>
                  <div className="history-card-main">
                    <div className="history-card-title">
                      <strong>{item.player_name}</strong>
                      <span>{item.created_at ? new Date(item.created_at).toLocaleString() : '时间未知'}</span>
                    </div>
                    <div className="history-card-meta">
                      <span><Target size={13} /> 覆盖 {coverage === undefined ? '—' : `${coverage.toFixed(0)}%`}</span>
                      <span><FileCheck2 size={13} /> {formatNumber(item.summary.effective_seconds ?? 0, 0)}s / {formatNumber(item.summary.target_seconds ?? 0, 0)}s</span>
                      <span><Activity size={13} /> {formatCount(item.summary.segment_count)} 片段</span>
                      <span><Users size={13} /> {formatCount(item.summary.replay_count)} 回放 · {formatCount(item.summary.chart_count)} 谱面</span>
                    </div>
                    <details className="history-config-details">
                      <summary>配置快照</summary>
                      <div className="history-config">
                      <span>{label}</span>
                      {sources.map((source) => <b key={source}>{source === 'malody' ? 'MalodyV' : source === 'osu' ? 'osu!mania' : source}</b>)}
                      {rules.map((rule) => <small key={rule}>{rule}</small>)}
                      <code title={item.analysis_id}>{item.analysis_id}</code>
                      </div>
                    </details>
                  </div>
                  <div className="history-card-actions">
                    <button className="button button-primary button-small history-open" type="button" onClick={() => props.onOpen(item.analysis_id)}>打开结果</button>
                    <button className="button button-quiet button-small task-delete" type="button" title="删除分析记录" onClick={() => props.onDelete(item.analysis_id)}><Trash2 size={13} />删除</button>
                  </div>
                </article>
              );
            })}
          </div>
          <div className="history-pagination">
            <span>共 {formatCount(props.data.total)} 条 · 第 {currentPage + 1} / {totalPages} 页</span>
            <div>
              <button className="button button-quiet button-small" type="button" disabled={currentPage <= 0 || props.busy} onClick={() => props.onOffsetChange(Math.max(0, props.offset - props.data!.limit))}>上一页</button>
              <button className="button button-quiet button-small" type="button" disabled={currentPage + 1 >= totalPages || props.busy} onClick={() => props.onOffsetChange(props.offset + props.data!.limit)}>下一页</button>
            </div>
          </div>
        </>
      ) : null}
    </section>
  );
}
