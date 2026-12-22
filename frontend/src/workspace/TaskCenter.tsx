import {
  Activity,
  FileClock,
  LoaderCircle,
  RotateCcw,
  RefreshCw,
  ScanSearch,
  Trash2,
  X,
} from 'lucide-react';
import { formatCount } from '../resultViewUtils';
import type { JobPage, JobRecord } from '../types';
import { InlineError } from './WorkspacePrimitives';
import {
  formatScanCreatedAt,
  isSuccess,
  isFailure,
  isTerminal,
  taskStatusLabel,
  taskStatusTone,
  taskProgressPresentation,
} from './workspaceViewUtils';

export type TaskCenterProps = {
  data: JobPage | null;
  busy: boolean;
  error: string;
  operationError: string;
  resultOpenError: string;
  offset: number;
  operationId: string;
  onOffsetChange: (offset: number) => void;
  onRefresh: () => void;
  onOpen: (job: JobRecord) => void;
  onCancel: (job: JobRecord) => void;
  onDelete: (job: JobRecord) => void;
  onResumeAnalysis: (job: JobRecord) => void;
  onOpenAnalysis: (analysisId: string) => void;
};

export function TaskCenter(props: TaskCenterProps) {
  const pageCount = props.data ? Math.max(1, Math.ceil(props.data.total / props.data.limit)) : 1;
  const pageIndex = props.data ? Math.floor(props.data.offset / props.data.limit) : 0;
  const activeCount = props.data?.total_active ?? props.data?.items.filter((item) => !isTerminal(item.status)).length ?? 0;

  return (
    <section className="surface task-center-surface">
      <div className="history-heading">
        <div>
          <h2>任务与记录</h2>
        </div>
        <div className="task-center-heading-actions">
          <span className="task-center-active-count"><span />{formatCount(activeCount)} 项进行中{props.data && props.data.total > props.data.limit && props.data.total_active === undefined && <span className="task-center-page-count">当前页</span>}</span>
          <button className="button button-secondary" type="button" onClick={props.onRefresh} disabled={props.busy}>
            {props.busy ? <LoaderCircle className="spin" size={14} /> : <RefreshCw size={14} />} 刷新任务
          </button>
        </div>
      </div>
      {props.error && <InlineError>{props.error}</InlineError>}
      {props.operationError && <InlineError>{props.operationError}</InlineError>}
      {props.resultOpenError && <InlineError>{props.resultOpenError}</InlineError>}
      {props.busy && !props.data && <div className="history-loading"><LoaderCircle className="spin" size={17} />正在读取任务记录…</div>}
      {!props.busy && props.data?.total === 0 && (
        <div className="history-empty"><FileClock size={24} /><strong>还没有任务记录</strong><span>启动目录扫描或玩家分析后，进度和历史会显示在这里。</span></div>
      )}
      {props.data?.items.length ? (
        <>
          <div className="task-center-list">
            {props.data.items.map((job) => {
              const active = !isTerminal(job.status);
              const isAnalysis = job.task_type === 'analysis';
              const label = isAnalysis ? '玩家分析' : '目录扫描';
              const status = taskStatusLabel(job.status);
              const busy = props.operationId === job.id;
              const progress = taskProgressPresentation(job);
              return (
                <article className={`task-card ${active ? 'is-active' : ''}`} key={job.id}>
                  <div className="task-card-mark">{isAnalysis ? <Activity size={17} /> : <ScanSearch size={17} />}</div>
                  <div className="task-card-content">
                    <div className="task-card-heading">
                      <span className={`task-status task-status-${taskStatusTone(job.status)}`}>{status}</span>
                      <strong>{label}{isAnalysis && job.player_name ? ` · ${job.player_name}` : ''}</strong>
                      <time>{formatScanCreatedAt(job.created_at)}</time>
                    </div>
                    <p className="task-card-message">{job.message || '任务尚未返回阶段消息'}</p>
                    {active && (
                      <div className="task-progress-track" role="progressbar" aria-label={`${label}${progress.detail ? `${progress.detail}阶段` : ''}进度`} aria-valuemin={0} aria-valuemax={100} aria-valuenow={progress.value} aria-valuetext={progress.valueText}>
                        <span style={{ width: `${progress.value}%` }} />
                      </div>
                    )}
                    <div className="task-card-meta">
                      <span>{active ? `进度 ${progress.valueText}` : `最后更新 ${formatScanCreatedAt(job.updated_at)}`}</span>
                      {isAnalysis && <span>{formatCount(job.replay_count ?? 0)} 份回放 · {formatCount(job.chart_count ?? 0)} 张谱面</span>}
                      {!isAnalysis && <span>{formatCount(job.replay_count ?? 0)} 份回放 · 匹配 {formatCount(job.matched_count ?? 0)} · 可分析 {formatCount(job.eligible_count ?? 0)} · 排除 {formatCount(job.rejected_count ?? 0)}</span>}
                      {job.cancel_reason && active && <span className="task-capability-note">{job.cancel_reason}</span>}
                    </div>
                  </div>
                  <div className="task-card-actions">
                    <button className="button button-quiet button-small" type="button" onClick={() => props.onOpen(job)}>详情</button>
                    {active && job.cancelable && (
                      <button className="button button-quiet button-small task-cancel" type="button" disabled={busy} onClick={() => props.onCancel(job)}>
                        {busy ? <LoaderCircle className="spin" size={13} /> : <X size={13} />}{job.status === 'cancelling' ? '正在取消' : '取消'}
                      </button>
                    )}
                    {isAnalysis && active && <button className="button button-quiet button-small" type="button" disabled={busy} onClick={() => props.onResumeAnalysis(job)}>{busy ? <LoaderCircle className="spin" size={13} /> : null}跟踪</button>}
                    {isAnalysis && isFailure(job.status) && <button className="button button-primary button-small task-resume" type="button" disabled={busy} onClick={() => props.onResumeAnalysis(job)}>{busy ? <LoaderCircle className="spin" size={13} /> : <RotateCcw size={13} />}恢复分析</button>}
                    {!active && job.deletable && (
                      <button className="button button-quiet button-small task-delete" type="button" disabled={busy} title="删除任务记录" onClick={() => props.onDelete(job)}>
                        {busy ? <LoaderCircle className="spin" size={13} /> : <Trash2 size={13} />}删除
                      </button>
                    )}
                    {isAnalysis && job.analysis_id && isTerminal(job.status) && isSuccess(job.status) && (
                      <button className="button button-primary button-small" type="button" onClick={() => props.onOpenAnalysis(job.analysis_id!)}>打开结果</button>
                    )}
                  </div>
                </article>
              );
            })}
          </div>
          {props.data.total > props.data.limit && (
            <div className="history-pagination">
              <span>共 {formatCount(props.data.total)} 条 · 第 {pageIndex + 1} / {pageCount} 页</span>
              <div>
                <button className="button button-quiet button-small" type="button" disabled={pageIndex === 0 || props.busy} onClick={() => props.onOffsetChange(Math.max(0, props.offset - props.data!.limit))}>上一页</button>
                <button className="button button-quiet button-small" type="button" disabled={pageIndex + 1 >= pageCount || props.busy} onClick={() => props.onOffsetChange(props.offset + props.data!.limit)}>下一页</button>
              </div>
            </div>
          )}
        </>
      ) : null}
    </section>
  );
}
