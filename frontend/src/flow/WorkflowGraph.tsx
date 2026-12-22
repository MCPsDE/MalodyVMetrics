import { useState } from 'react';
import { Check, CircleDot, Layers3, X } from 'lucide-react';
import type { JsonRecord } from '../types';
import { FIELD_NAMES, formatted, label, numericalMetrics, record, rows } from './model';
import { CounterBars } from './Timeline';
import './workflow-graph.css';

type Props = { workflow?: JsonRecord | null; compact?: boolean };

export default function WorkflowGraph({ workflow, compact = false }: Props) {
  const stages = rows(workflow?.stages);
  const [selected, setSelected] = useState('');
  const active = stages.find((stage) => String(stage.id ?? stage.stage) === selected)
    ?? stages.find((stage) => String(stage.id ?? stage.stage) === workflow?.current_stage)
    ?? stages.find((stage) => stage.status === 'running')
    ?? stages[stages.length - 1];
  if (!stages.length) return <div className="flow-empty-inline"><Layers3 size={18} />此任务未保存阶段快照</div>;
  const metrics = numericalMetrics(active ?? {});
  const reasons = record(active?.rejection_reasons);
  const item = record(active?.last_item ?? active?.current_item ?? workflow?.current_item);
  const data = record(item.data);
  const currentMetrics = numericalMetrics(data);
  const windows = record(data.windows);
  const activeId = String(active?.id ?? active?.stage ?? '');
  const runningStage = stages.find((stage) => stage.status === 'running');
  const currentStageId = String(workflow?.current_stage ?? runningStage?.id ?? runningStage?.stage ?? '');
  const statusLabels: Record<string, string> = {
    completed: '已完成',
    reused: '复用缓存',
    running: '处理中',
    failed: '失败',
    cancelled: '已取消',
    canceled: '已取消',
    skipped: '已跳过',
    pending: '待处理',
  };
  return (
    <section className={`workflow-graph ${compact ? 'is-compact' : ''}`} aria-label="任务实时数据流">
      <ol className="workflow-nodes" role="list" aria-label="任务处理阶段" tabIndex={0}>
        {stages.map((stage, index) => {
          const stageId = String(stage.id ?? stage.stage ?? index);
          const status = String(stage.status ?? 'pending');
          const processed = typeof stage.processed === 'number' ? stage.processed : undefined;
          const total = typeof stage.total === 'number' && stage.total > 0 ? stage.total : undefined;
          const stageProgress = total === undefined || processed === undefined
            ? undefined
            : Math.max(0, Math.min(100, processed / total * 100));
          const stageLabel = typeof stage.label === 'string' ? stage.label : label(stageId);
          const stageStatusLabel = statusLabels[status] ?? statusLabels.pending;
          const isCurrent = stageId === currentStageId || status === 'running';
          const rejected = typeof stage.rejected === 'number' ? stage.rejected : undefined;
          return (
            <li className="workflow-step" key={stageId}>
              <button
                type="button"
                className={`workflow-node is-${status} ${activeId === stageId ? 'is-selected' : ''} ${isCurrent ? 'is-current' : ''}`}
                onClick={() => setSelected(stageId)}
                aria-label={`${stageLabel}，${stageStatusLabel}${processed === undefined ? '' : `，已处理 ${formatted(processed, 0)}`}${total === undefined ? '' : `，共 ${formatted(total, 0)}`}${stageProgress === undefined ? '' : `，完成 ${formatted(stageProgress, 1)}%`}${rejected === undefined ? '' : `，排除 ${formatted(rejected, 0)}`}`}
                aria-pressed={activeId === stageId}
                aria-current={isCurrent ? 'step' : undefined}
              >
                <span className="workflow-node-index" aria-hidden="true">
                  {status === 'completed' || status === 'reused' ? <Check size={16} /> : status === 'failed' ? <X size={16} /> : String(index + 1).padStart(2, '0')}
                </span>
                <span className="workflow-node-state">{isCurrent && <i aria-hidden="true" />}{stageStatusLabel}</span>
                <strong>{stageLabel}</strong>
                <span className="workflow-node-count">
                  <b>{processed === undefined ? '—' : formatted(processed, 0)}</b>
                  {total !== undefined && <span> / {formatted(total, 0)}</span>}
                  <small>已处理</small>
                </span>
                {stageProgress !== undefined && (
                  <span
                    className="workflow-node-progress"
                    aria-hidden="true"
                  >
                    <i style={{ width: `${stageProgress}%` }} />
                  </span>
                )}
                <span className="workflow-node-meta">
                  {rejected !== undefined && <span className="workflow-rejected">排除 <b>{formatted(rejected, 0)}</b></span>}
                  {stageProgress !== undefined && <span className="workflow-node-percent">{formatted(stageProgress, 1)}%</span>}
                </span>
              </button>
              {index < stages.length - 1 && <span className="workflow-connector" aria-hidden="true" />}
            </li>
          );
        })}
      </ol>
      {active && <div className="workflow-stage-details">
        <div className="flow-stage-title">
          <CircleDot size={18} aria-hidden="true" />
          <strong>{typeof active.label === 'string' ? active.label : label(String(active.id ?? active.stage ?? ''))}</strong>
          <span className={`workflow-detail-status is-${String(active.status ?? 'pending')}`}>{statusLabels[String(active.status ?? 'pending')] ?? statusLabels.pending}</span>
        </div>
        <div className="flow-metrics">{metrics.map(([name, value], index) => <div key={`${name}-${index}`}><span>{name}</span><strong>{formatted(value, 0)}</strong></div>)}</div>
        {Object.keys(reasons).length > 0 && <div className="flow-reasons" aria-label="排除原因">{Object.entries(reasons).map(([reason, value]) => <span key={reason}>{FIELD_NAMES[reason] ?? reason}<b>{String(value)}</b></span>)}</div>}
        {typeof active.current_file === 'string' && <code className="flow-file">{active.current_file}</code>}
        {typeof item.file_name === 'string' && <div className="workflow-current-item"><header><strong>{item.file_name}</strong><span>{String(item.player_name ?? item.status ?? '')}</span></header>
          {!compact && <>
            <div className="flow-metrics">{currentMetrics.map(([name, value], index) => <div key={`${name}-${index}`}><span>{name}</span><strong>{formatted(value)}</strong></div>)}</div>
            {Object.keys(record(data.family_counts)).length > 0 && <CounterBars data={record(data.family_counts)} />}
            {Object.keys(record(data.duration_class_counts)).length > 0 && <CounterBars data={record(data.duration_class_counts)} />}
            {Object.keys(windows).length > 0 && <div className="workflow-acc-values">{Object.entries(windows).map(([window, raw]) => <span key={window}>{window}ms<b>{formatted(record(raw).value_percent)}%</b></span>)}</div>}
            {typeof data.chart_hash === 'string' && <code>{data.chart_hash}</code>}
            {typeof record(item.rejection).reason === 'string' && <div className="flow-error">{String(record(item.rejection).reason)}</div>}
          </>}
        </div>}
      </div>}
    </section>
  );
}
