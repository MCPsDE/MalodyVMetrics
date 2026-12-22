import { useEffect, useRef } from 'react';
import { ArrowRight, LoaderCircle, RotateCcw, X } from 'lucide-react';
import type { JsonRecord, JobRecord } from '../types';
import LiveTaskFlow from '../flow/LiveTaskFlow';
import LiveReplayExplorer from '../flow/LiveReplayExplorer';
import LiveScanReplayExplorer from '../flow/LiveScanReplayExplorer';
import useDialogFocus from '../flow/useDialogFocus';
import { InlineError } from './WorkspacePrimitives';
import {
  formatCount,
  formatScanCreatedAt,
  isSuccess,
  isFailure,
  objectOf,
  taskStatusLabel,
  taskStatusTone,
  taskProgressPresentation,
  textOf,
} from './workspaceViewUtils';

export type JobDetailsDialogProps = {
  job: JobRecord;
  details: JsonRecord | null;
  error: string;
  operationId: string;
  onClose: () => void;
  onOpenAnalysis: (analysisId: string) => void;
  onResumeAnalysis: (job: JobRecord) => void;
};

export function JobDetailsDialog(props: JobDetailsDialogProps) {
  const dialogRef = useRef<HTMLElement>(null);
  useDialogFocus(dialogRef, true);
  useEffect(() => {
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') props.onClose();
    };
    window.addEventListener('keydown', closeOnEscape);
    return () => window.removeEventListener('keydown', closeOnEscape);
  }, [props.onClose]);
  const details = objectOf(props.details);
  const players = Array.isArray(details.players) ? details.players : [];
  const exclusions = objectOf(details.exclusions);
  const configuration = objectOf(details.configuration ?? props.job.configuration);
  const parameters = objectOf(configuration.parameters);
  const moduleSelection = objectOf(configuration.module_selection);
  const sourceScan = textOf(details.scan_id) || props.job.scan_id || '—';
  const progress = taskProgressPresentation(props.job);
  return (
    <div className="task-detail-backdrop" role="presentation" onMouseDown={(event) => event.target === event.currentTarget && props.onClose()}>
      <section ref={dialogRef} className="task-detail-dialog" role="dialog" aria-modal="true" aria-labelledby="task-detail-title" tabIndex={-1}>
        <div className="task-detail-heading">
          <div><h2 id="task-detail-title">{props.job.task_type === 'analysis' ? '分析任务' : '扫描任务'}</h2></div>
          <button className="icon-button" type="button" aria-label="关闭详情" onClick={props.onClose}><X size={17} /></button>
        </div>
        <div className="task-detail-status-row"><span className={`task-status task-status-${taskStatusTone(props.job.status)}`}>{taskStatusLabel(props.job.status)}</span><span>{progress.valueText}</span><time>{formatScanCreatedAt(props.job.updated_at)}</time></div>
        <div className="task-detail-message">{props.job.message || props.job.error || '暂无任务说明'}</div>
        <LiveTaskFlow jobId={props.job.id} initial={objectOf(details.workflow ?? props.job.workflow)} />
        {props.job.task_type === 'scan' && <LiveScanReplayExplorer scanId={props.job.id} status={props.job.status} />}
        {props.job.task_type === 'analysis' && <LiveReplayExplorer jobId={props.job.id} />}
        {props.error && <InlineError>{props.error}</InlineError>}
        <dl className="task-detail-grid">
          <div><dt>任务编号</dt><dd>{props.job.id}</dd></div>
          <div><dt>创建时间</dt><dd>{formatScanCreatedAt(props.job.created_at)}</dd></div>
          {props.job.task_type === 'analysis' && <><div><dt>玩家</dt><dd>{props.job.player_name || '未知玩家'}</dd></div><div><dt>来源扫描</dt><dd>{sourceScan}</dd></div><div><dt>回放 / 谱面</dt><dd>{formatCount(props.job.replay_count ?? 0)} / {formatCount(props.job.chart_count ?? 0)}</dd></div></>}
          {props.job.task_type === 'scan' && <><div><dt>回放 / 匹配</dt><dd>{formatCount(Number(details.replay_count ?? 0))} / {formatCount(Number(details.matched_count ?? 0))}</dd></div><div><dt>可分析 / 排除</dt><dd>{formatCount(Number(details.eligible_count ?? 0))} / {formatCount(Number(details.rejected_count ?? 0))}</dd></div><div><dt>检测到的玩家</dt><dd>{players.map((raw) => textOf(objectOf(raw).name)).filter(Boolean).join('、') || '尚无玩家信息'}</dd></div><div><dt>排除原因</dt><dd>{Object.entries(exclusions).map(([reason, count]) => `${reason}：${String(count)}`).join(' · ') || '暂无'}</dd></div></>}
        </dl>
        {props.job.task_type === 'analysis' && Object.keys(configuration).length > 0 && (
          <div className="task-detail-configuration">
            <h3>分析配置</h3>
            <div><strong>参数</strong><span>{Object.entries(parameters).map(([key, value]) => `${key}: ${String(value)}`).join(' · ') || '未保存参数'}</span></div>
            <div><strong>模块</strong><span>{Object.entries(moduleSelection).map(([stage, module]) => `${stage}: ${String(module)}`).join(' · ') || '未保存模块选择'}</span></div>
          </div>
        )}
        {props.job.analysis_id && isSuccess(props.job.status) && <button className="button button-primary" type="button" onClick={() => props.onOpenAnalysis(props.job.analysis_id!)}>打开分析结果 <ArrowRight size={14} /></button>}
        {props.job.task_type === 'analysis' && isFailure(props.job.status) && <button className="button button-primary task-resume" type="button" disabled={props.operationId === props.job.id} onClick={() => props.onResumeAnalysis(props.job)}>{props.operationId === props.job.id ? <LoaderCircle className="spin" size={15} /> : <RotateCcw size={15} />}恢复分析</button>}
      </section>
    </div>
  );
}
