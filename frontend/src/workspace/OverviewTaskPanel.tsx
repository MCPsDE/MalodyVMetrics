import { ArrowRight, LoaderCircle } from 'lucide-react';
import type { JobRecord } from '../types';
import WorkflowGraph from '../flow/WorkflowGraph';
import { record } from '../flow/model';
import { taskProgressPresentation } from './workspaceViewUtils';

type Props = {
  job: JobRecord;
  onOpen: () => void;
};

export function OverviewTaskPanel({ job, onOpen }: Props) {
  const progress = taskProgressPresentation(job);
  const workflow = record(job.workflow);
  const currentItem = record(workflow.current_item);
  const taskType = job.task_type === 'scan' ? '目录扫描' : '玩家分析';

  return (
    <section className="overview-task-panel" aria-labelledby="overview-task-title">
      <header className="overview-task-heading">
        <div className="overview-task-title">
          <LoaderCircle className="spin" size={20} aria-hidden="true" />
          <div>
            <h3 id="overview-task-title">{taskType}正在运行</h3>
            <span>{job.player_name || String(currentItem.file_name ?? job.message)}</span>
          </div>
        </div>
        <strong>{progress.headline}{progress.detail && <span>{progress.detail}</span>}</strong>
      </header>
      <div className="overview-task-progress" role="progressbar" aria-label={`${taskType}${progress.detail ? `${progress.detail}阶段` : ''}进度`} aria-valuemin={0} aria-valuemax={100} aria-valuenow={progress.value} aria-valuetext={progress.valueText}>
        <span style={{ width: `${progress.value}%` }} />
      </div>
      <p className="overview-task-message">{job.message}</p>
      {Array.isArray(workflow.stages) && workflow.stages.length > 0 && (
        <WorkflowGraph workflow={workflow} compact />
      )}
      <button className="text-button overview-task-open" type="button" onClick={onOpen}>
        查看完整任务过程 <ArrowRight size={16} aria-hidden="true" />
      </button>
    </section>
  );
}
