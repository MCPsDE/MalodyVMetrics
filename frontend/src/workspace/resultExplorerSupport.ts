import type { DimensionRecord } from '../types';
import type { TimeFilter } from '../resultViewUtils';

export type ScopeFilter = '全部' | 'RC' | 'LN';
export type LevelFilter = '全部层级' | 'total' | 'major' | 'sub';
export type ChartMode = 'radar' | 'rank' | 'columns' | 'heatmap' | 'scatter' | 'table' | 'flow';

export const DIMENSION_NAMES: Record<Exclude<LevelFilter, '全部层级'>, string> = {
  total: '总值',
  major: '大类',
  sub: '小类',
};

function objectOf(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

function numeric(value: unknown): number | undefined {
  if (value === null || value === undefined || typeof value === 'boolean') return undefined;
  const parsed = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(parsed) ? parsed : undefined;
}

function levelAliases(level: Exclude<LevelFilter, '全部层级'>): string[] {
  if (level === 'total') return ['total', 'overall'];
  if (level === 'major') return ['major', 'parent'];
  return ['sub', 'minor'];
}

export function levelMatches(dimension: DimensionRecord, level: LevelFilter): boolean {
  if (level === '全部层级') return true;
  return levelAliases(level).includes(String(dimension.level).toLowerCase());
}

export function dimensionCoverage(
  dimension: DimensionRecord,
  duration: TimeFilter,
  windowMs: number,
): number | undefined {
  const quality = objectOf(dimension.quality);
  const durationQuality = objectOf(quality[duration] ?? quality[duration === 'regular' ? '常规' : duration === 'burst' ? '爆发' : '耐力']);
  const metric = objectOf(durationQuality[String(windowMs)] ?? durationQuality[`baka-${windowMs}`]);
  const effective = numeric(metric.effective_seconds);
  const target = numeric(metric.target_seconds);
  if (effective !== undefined && target !== undefined && target > 0) return effective / target * 100;
  const coverage = numeric(metric.coverage);
  if (coverage === undefined) return undefined;
  return coverage <= 1 ? coverage * 100 : coverage;
}
