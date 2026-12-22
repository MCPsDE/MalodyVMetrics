import type { JsonRecord } from '../types';

export const ACCURACY_WINDOW_NAMES: Record<number, string> = {
  50: '准度',
  100: '常规',
  200: '糊力',
};

export function objectOf(value: unknown): JsonRecord {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as JsonRecord
    : {};
}

export function numeric(value: unknown): number | undefined {
  if (value === null || value === undefined || typeof value === 'boolean') return undefined;
  if (typeof value === 'string' && !value.trim()) return undefined;
  const parsed = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(parsed) ? parsed : undefined;
}

export function formatNumber(value: number | undefined, digits = 2): string {
  return value === undefined || !Number.isFinite(value) ? '—' : value.toFixed(digits);
}

export function normalizePercent(value: number | undefined): number | undefined {
  if (value === undefined) return undefined;
  return value > 1 ? value : value * 100;
}

export function isTerminal(status: string): boolean {
  return isSuccess(status) || isFailure(status);
}

export function isSuccess(status: string): boolean {
  return ['completed', 'complete', 'success', 'succeeded', 'done', 'ready', 'finished', 'scanned', 'matched'].includes(status);
}

export function isFailure(status: string): boolean {
  return ['failed', 'failure', 'error', 'cancelled', 'canceled'].includes(status);
}

export function taskStatusLabel(status: string): string {
  if (status === 'queued') return '排队中';
  if (status === 'scanning' || status === 'running') return '运行中';
  if (status === 'cancelling') return '正在取消';
  if (status === 'cancelled' || status === 'canceled') return '已取消';
  if (isFailure(status)) return '失败';
  if (isSuccess(status)) return '已完成';
  return status || '状态未知';
}

export function taskStatusTone(status: string): string {
  if (status === 'queued') return 'queued';
  if (status === 'scanning' || status === 'running' || status === 'cancelling') return 'running';
  if (status === 'cancelled' || status === 'canceled') return 'cancelled';
  return isFailure(status) ? 'failed' : 'complete';
}

export function formatScanCreatedAt(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '时间未知' : date.toLocaleString('zh-CN');
}

export function textOf(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

export function formatProgress(progress: number): string {
  return `${new Intl.NumberFormat('zh-CN', {
    useGrouping: false,
    maximumFractionDigits: 3,
  }).format(progress)}%`;
}

export function taskProgressPresentation(job: {
  task_type: string;
  status: string;
  progress: number;
  message: string;
  workflow?: JsonRecord;
}): { value: number; headline: string; detail: string; valueText: string } {
  const fallback = Math.max(0, Math.min(100, Number.isFinite(job.progress) ? job.progress : 0));
  const currentStage = textOf(objectOf(job.workflow).current_stage);
  if (job.task_type !== 'analysis' || job.status !== 'running' || !['accuracy', 'difficulty'].includes(currentStage)) {
    return { value: fallback, headline: formatProgress(fallback), detail: '', valueText: formatProgress(fallback) };
  }

  const stages = Array.isArray(objectOf(job.workflow).stages)
    ? objectOf(job.workflow).stages as JsonRecord[]
    : [];
  const accuracy = numeric(stages.find((stage) => stage.stage === 'accuracy')?.processed) ?? 0;
  const difficulty = numeric(stages.find((stage) => stage.stage === 'difficulty')?.processed) ?? 0;
  const headline = `${formatCount(accuracy)} ACC`;
  const detail = `难度 ${formatCount(difficulty)} · 进度估值 ${formatProgress(fallback)}`;
  return {
    value: fallback,
    headline,
    detail,
    valueText: `${headline} · ${detail}`,
  };
}

export function formatCount(value: number | undefined): string {
  return value === undefined ? '—' : new Intl.NumberFormat('zh-CN').format(value);
}
