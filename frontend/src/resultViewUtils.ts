import type { DimensionRecord } from './types';

export type TimeFilter = 'burst' | 'regular' | 'endurance';
export type FusionFilter = string;

export const DURATION_NAMES: Record<TimeFilter, string> = {
  burst: '爆发',
  regular: '常规',
  endurance: '耐力',
};

export const SCOPE_COLORS: Record<string, string> = {
  RC: '#6f75ed',
  LN: '#2eaf91',
};

function objectOf(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

function numeric(value: unknown): number | undefined {
  if (value === null || value === undefined || typeof value === 'boolean') return undefined;
  if (typeof value === 'string' && !value.trim()) return undefined;
  const parsed = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(parsed) ? parsed : undefined;
}

export function dimensionScore(
  dimension: DimensionRecord,
  duration: TimeFilter,
  windowMs: number,
  fusion: Exclude<FusionFilter, 'compare'>,
): number | undefined {
  const values = objectOf(dimension.values);
  const byDuration = objectOf(values[duration] ?? values[DURATION_NAMES[duration]]);
  const byWindow = objectOf(byDuration[String(windowMs)] ?? byDuration[`baka-${windowMs}`]);
  const raw = byWindow[fusion] ?? byWindow.score ?? byWindow.value;
  const direct = numeric(raw);
  if (direct !== undefined) return direct;
  const compatibility = numeric(byDuration[fusion] ?? byDuration.score ?? byDuration.value);
  if (compatibility !== undefined) return compatibility;
  return Object.keys(values).length ? undefined : numeric(dimension.score);
}

export function durationMatches(seconds: number, selected: TimeFilter, durationClass?: string): boolean {
  if (durationClass === 'burst') return selected === 'burst';
  if (durationClass === 'regular') return selected === 'regular';
  if (durationClass === 'endurance') return selected === 'regular' || selected === 'endurance';
  if (selected === 'burst') return seconds > 5 && seconds < 10;
  if (selected === 'regular') return seconds >= 10;
  return seconds >= 30;
}

export function formatCount(value: number | undefined): string {
  return value === undefined ? '—' : new Intl.NumberFormat('zh-CN').format(value);
}
