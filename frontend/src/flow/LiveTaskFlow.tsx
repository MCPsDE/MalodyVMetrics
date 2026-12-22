import { useEffect, useState } from 'react';
import { getJobProgress } from '../api';
import type { JsonRecord } from '../types';
import { record, rows } from './model';
import WorkflowGraph from './WorkflowGraph';

const TERMINAL = new Set(['completed', 'complete', 'success', 'failed', 'error', 'cancelled', 'canceled']);

function mergeItem(previous: JsonRecord, next: JsonRecord): JsonRecord {
  if (!Object.keys(previous).length) return next;
  if (!Object.keys(next).length) return previous;
  if (previous.file_name !== next.file_name) return next;
  return { ...previous, ...next, data: next.data ?? previous.data };
}

function mergeWorkflow(previous: JsonRecord, next: JsonRecord): JsonRecord {
  const previousStages = new Map(
    rows(previous.stages).map((stage) => [String(stage.stage ?? ''), stage] as const),
  );
  const currentItem = mergeItem(record(previous.current_item), record(next.current_item));
  const currentStage = String(next.current_stage ?? '');
  const stages = rows(next.stages).map((stage) => {
    const stageId = String(stage.stage ?? '');
    const prior = previousStages.get(stageId) ?? {};
    const incomingItem = stageId === currentStage && currentItem.stage === stageId
      ? currentItem
      : record(stage.last_item);
    return {
      ...prior,
      ...stage,
      last_item: mergeItem(record(prior.last_item), incomingItem),
    };
  });
  return {
    ...previous,
    ...next,
    current_item: currentItem,
    stages,
  };
}

export default function LiveTaskFlow({ jobId, initial }: { jobId: string; initial: JsonRecord }) {
  const [workflow, setWorkflow] = useState(initial);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof window.setTimeout> | undefined;
    setWorkflow(initial);
    setError('');
    async function poll() {
      try {
        const job = await getJobProgress(jobId);
        if (!active) return;
        const value = record(job.workflow);
        if (Array.isArray(value.stages)) {
          setWorkflow((previous) => mergeWorkflow(previous, value));
        }
        setError('');
        if (!TERMINAL.has(String(job.status).toLowerCase())) timer = window.setTimeout(() => void poll(), 1500);
      } catch (failure) {
        if (!active) return;
        setError(failure instanceof Error ? failure.message : '任务状态读取失败');
        timer = window.setTimeout(() => void poll(), 3000);
      }
    }
    void poll();
    return () => { active = false; if (timer !== undefined) window.clearTimeout(timer); };
  }, [jobId]);
  return <>{error && <div className="flow-error">{error}</div>}<WorkflowGraph workflow={workflow} /></>;
}
