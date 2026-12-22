import type { DimensionQualityMetrics, DimensionRecord, JsonRecord } from './types';

export type LifecycleScoreRow = {
  bucket: string;
  windowMs?: number;
  fusion?: string;
  score?: number;
  selectedFusion: boolean;
  source?: 'lifecycle' | 'analysis';
  missingReason?: string;
};

export type LifecycleBudgetScores = {
  bucket: string;
  rows: LifecycleScoreRow[];
  quality?: DimensionQualityMetrics;
};

export function recordOf(value: unknown): JsonRecord {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as JsonRecord : {};
}

export function numeric(value: unknown): number | undefined {
  if (typeof value === 'boolean' || value === null || value === undefined) return undefined;
  if (typeof value === 'string' && !value.trim()) return undefined;
  if (typeof value !== 'number' && typeof value !== 'string') return undefined;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : undefined;
}

export function formatNumber(value: unknown, digits = 2): string {
  const parsed = numeric(value);
  return parsed === undefined ? '未保存' : parsed.toFixed(digits);
}

export function fusionKey(value: string): string {
  if (value === 'weighted-mean') return 'weighted';
  if (value === 'recompute-joined') return 'recomputed';
  return value;
}

export function fragmentIdFromSegmentId(segmentId: string): string {
  const separator = segmentId.lastIndexOf(':');
  return separator > 0 ? segmentId.slice(0, separator) : segmentId;
}

export function fusionLabel(value: string | undefined): string {
  if (!value) return '融合口径未保存';
  const key = fusionKey(value);
  if (key === 'weighted') return '片段加权均值';
  if (key === 'recomputed') return '拼接后重算';
  return `自定义融合 · ${key}`;
}

export function bucketLabel(value: string): string {
  return ({ burst: '爆发', regular: '常规', endurance: '耐力' } as Record<string, string>)[value] ?? value;
}

export function selectedBuckets(data: JsonRecord): string[] | undefined {
  return Array.isArray(data.selected_for_budgets)
    ? [...new Set(data.selected_for_budgets.filter((bucket): bucket is string => typeof bucket === 'string' && !!bucket))]
    : undefined;
}

export function lifecycleBudgetScores(
  segmentData: JsonRecord,
  scoreData: JsonRecord,
  dimensions: DimensionRecord[],
  configuredFusion?: string,
): LifecycleBudgetScores[] {
  const buckets = selectedBuckets(segmentData) ?? [];
  const dimensionId = typeof segmentData.dimension_id === 'string' ? segmentData.dimension_id : undefined;
  const dimension = dimensionId ? dimensions.find((item) => item.id === dimensionId) : undefined;
  const values = recordOf(dimension?.values);
  const rawWindow = numeric(segmentData.window_ms);
  const windowMs = rawWindow !== undefined && rawWindow > 0 ? rawWindow : undefined;
  const matchingDimension = !!dimensionId && scoreData.dimension_id === dimensionId;
  const contributions = matchingDimension
    ? (Array.isArray(scoreData.contributions) ? scoreData.contributions : [scoreData]).map(recordOf)
    : [];
  const savedFusion = configuredFusion || (matchingDimension && typeof scoreData.fusion === 'string' ? scoreData.fusion : undefined);
  const normalizedFusion = savedFusion ? fusionKey(savedFusion) : undefined;
  const selectedFusion = normalizedFusion && !['compare', 'both'].includes(normalizedFusion)
    ? normalizedFusion
    : undefined;

  return buckets.map((bucket) => {
    const windowValues = windowMs === undefined ? {} : recordOf(recordOf(values[bucket])[String(windowMs)]);
    const savedValues = new Map(
      Object.entries(windowValues)
        .filter(([key, value]) => key !== 'score' && key !== 'value' && (value === null || numeric(value) !== undefined))
        .map(([key, value]) => [fusionKey(key), numeric(value)]),
    );
    const matchingContributions = contributions.filter((item) =>
      item.bucket === bucket
      && windowMs !== undefined
      && numeric(item.window_ms) === windowMs
      && typeof item.fusion === 'string'
      && !!item.fusion,
    );
    const fusions = new Set([
      ...matchingContributions.map((item) => fusionKey(String(item.fusion))),
      ...savedValues.keys(),
      ...(selectedFusion ? [selectedFusion] : []),
    ]);
    const rows = (fusions.size ? [...fusions] : [undefined]).map((fusion): LifecycleScoreRow => {
      const contribution = fusion
        ? matchingContributions.find((item) => fusionKey(String(item.fusion)) === fusion)
        : undefined;
      const contributionScore = contribution?.available === false ? undefined : numeric(contribution?.score);
      const dimensionScore = fusion ? savedValues.get(fusion) : undefined;
      const score = contributionScore ?? dimensionScore;
      const missingReason = score !== undefined ? undefined
        : windowMs === undefined ? '片段未保存有效判窗。'
          : !fusion ? '未保存可对应的融合口径。'
            : typeof contribution?.missing_reason === 'string' ? contribution.missing_reason
              : '当前预算桶、判窗和融合口径的聚合值未保存。';
      return {
        bucket,
        windowMs,
        fusion,
        score,
        selectedFusion: !!fusion && fusion === selectedFusion,
        source: contributionScore !== undefined ? 'lifecycle' : dimensionScore !== undefined ? 'analysis' : undefined,
        missingReason,
      };
    });
    return {
      bucket,
      rows,
      quality: windowMs === undefined ? undefined : dimension?.quality?.[bucket]?.[String(windowMs)],
    };
  });
}
