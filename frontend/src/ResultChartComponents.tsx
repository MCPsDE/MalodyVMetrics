import { lazy, Suspense, type ReactNode } from 'react';
import { BarChart3, Info, LoaderCircle } from 'lucide-react';
import type { DimensionRecord, SegmentRecord } from './types';
import { formatCount, DURATION_NAMES, type TimeFilter } from './resultViewUtils';

const EChart = lazy(() => import('./EChart'));

function dimensionRejectionTotal(
  dimensions: DimensionRecord[],
  duration: TimeFilter,
  windowMs: number,
  key: 'rejected_low_accuracy' | 'rejected_unavailable_accuracy',
  allDurations = false,
): number | undefined {
  let total = 0;
  let available = false;
  const durations: TimeFilter[] = allDurations
    ? ['burst', 'regular', 'endurance']
    : [duration];
  for (const dimension of dimensions) {
    for (const bucket of durations) {
      const raw = dimension.quality?.[bucket]?.[String(windowMs)]?.[key];
      const value = typeof raw === 'number' && Number.isFinite(raw) ? raw : undefined;
      if (value !== undefined && value >= 0) {
        total += value;
        available = true;
      }
    }
  }
  return available ? total : undefined;
}

function summarizeChartSegments(
  segments: SegmentRecord[],
  durationBudget: TimeFilter,
  fallbackReplays?: number,
  fallbackCharts?: number,
) {
  type ReplayExposure = { intervals: Array<[number, number]>; fallbackSeconds: number };
  type SourceSummary = {
    fragments: Set<string>;
    replays: Set<string>;
    charts: Set<string>;
    exposures: Map<string, ReplayExposure>;
  };
  const fragmentIds = new Set<string>();
  const selectedFragmentIds = new Set<string>();
  const replayIds = new Set<string>();
  const chartIds = new Set<string>();
  const exposureFragmentIds = new Set<string>();
  const bySource = new Map<string, SourceSummary>();
  for (const segment of segments) {
    const fragmentId = segment.id.replace(/:(50|100|200)$/, '');
    fragmentIds.add(fragmentId);
    if (segment.selected_for_budgets?.includes(durationBudget)) selectedFragmentIds.add(fragmentId);
    const replayId = segment.replay_id || segment.replay_name;
    const chartId = segment.chart_hash || segment.chart_name;
    if (replayId) replayIds.add(replayId);
    if (chartId) chartIds.add(chartId);

    if (exposureFragmentIds.has(fragmentId)) continue;
    exposureFragmentIds.add(fragmentId);
    const source = segment.source || 'unknown';
    let sourceSummary = bySource.get(source);
    if (!sourceSummary) {
      sourceSummary = {
        fragments: new Set(),
        replays: new Set(),
        charts: new Set(),
        exposures: new Map(),
      };
      bySource.set(source, sourceSummary);
    }
    sourceSummary.fragments.add(fragmentId);
    const exposureReplayId = replayId || `missing-${fragmentId}`;
    sourceSummary.replays.add(exposureReplayId);
    if (chartId) sourceSummary.charts.add(chartId);

    let exposure = sourceSummary.exposures.get(exposureReplayId);
    if (!exposure) {
      exposure = { intervals: [], fallbackSeconds: 0 };
      sourceSummary.exposures.set(exposureReplayId, exposure);
    }
    if (
      typeof segment.start_ms === 'number'
      && Number.isFinite(segment.start_ms)
      && typeof segment.end_ms === 'number'
      && Number.isFinite(segment.end_ms)
      && segment.end_ms > segment.start_ms
    ) {
      exposure.intervals.push([segment.start_ms, segment.end_ms]);
    } else {
      exposure.fallbackSeconds += segment.duration_seconds;
    }
  }

  const sourceSummary = Array.from(bySource, ([source, summary]) => {
    let durationSeconds = 0;
    for (const exposure of summary.exposures.values()) {
      exposure.intervals.sort((left, right) => left[0] - right[0]);
      let intervalStart: number | undefined;
      let intervalEnd: number | undefined;
      for (const [start, end] of exposure.intervals) {
        if (intervalStart === undefined || intervalEnd === undefined) {
          intervalStart = start;
          intervalEnd = end;
        } else if (start <= intervalEnd) {
          intervalEnd = Math.max(intervalEnd, end);
        } else {
          durationSeconds += (intervalEnd - intervalStart) / 1000;
          intervalStart = start;
          intervalEnd = end;
        }
      }
      if (intervalStart !== undefined && intervalEnd !== undefined) {
        durationSeconds += (intervalEnd - intervalStart) / 1000;
      }
      durationSeconds += exposure.fallbackSeconds;
    }
    const sourceName = source === 'malody' ? 'MalodyV' : source === 'osu' ? 'osu!mania' : '其他';
    return `${sourceName} ${summary.fragments.size} 段 / ${summary.replays.size} 次回放 / ${summary.charts.size} 张谱面 / ${formatCount(Math.round(durationSeconds))}s 分类区间并集`;
  }).join(' · ') || '';
  return {
    fragmentCount: fragmentIds.size,
    selectedFragmentCount: selectedFragmentIds.size,
    replayCount: replayIds.size || fallbackReplays,
    chartCount: chartIds.size || fallbackCharts,
    sourceSummary,
  };
}

export function RadarDimensionPicker(props: {
  dimensions: DimensionRecord[];
  selectedIds: string[] | null;
  onToggle: (dimensionId: string) => void;
  onSelectAll: () => void;
  onClear: () => void;
}) {
  const selectedCount = props.selectedIds === null
    ? props.dimensions.length
    : props.dimensions.filter((dimension) => props.selectedIds!.includes(dimension.id)).length;

  return (
    <details className="radar-axis-picker">
      <summary>
        <span>雷达维度</span>
        <b data-testid="radar-axis-count">{selectedCount}/{props.dimensions.length} 个已选</b>
      </summary>
      <div className="radar-axis-picker-body">
        <div className="radar-axis-picker-actions">
          <div>
            <button className="text-button" type="button" onClick={props.onSelectAll}>全选</button>
            <button className="text-button" type="button" onClick={props.onClear}>清空</button>
          </div>
        </div>
        <div className="radar-axis-options" role="group" aria-label="雷达图维度">
          {props.dimensions.map((dimension) => (
            <label key={dimension.id}>
              <input
                type="checkbox"
                checked={props.selectedIds === null || props.selectedIds.includes(dimension.id)}
                onChange={() => props.onToggle(dimension.id)}
              />
              <span>{dimension.label}</span>
              <small>{dimension.scope}</small>
            </label>
          ))}
          {!props.dimensions.length && <span className="radar-axis-empty">当前层级没有可选择的维度。</span>}
        </div>
      </div>
    </details>
  );
}

export function ChartPanel(props: {
  title: string;
  subTitle: string;
  icon: ReactNode;
  dimensions: DimensionRecord[];
  segments: SegmentRecord[];
  accuracyFilteredOut?: number;
  durationBudget: TimeFilter;
  durationLabel?: string;
  windowMs: number;
  fusionLabel: string;
  hasSegmentDetails: boolean;
  totalSegments?: number;
  selectedSegments?: number;
  totalReplays?: number;
  totalCharts?: number;
  coverageWarnings: number;
  allDurations?: boolean;
  exclusions: Record<string, number>;
  exclusionUnits?: Record<string, string>;
  children: ReactNode;
}) {
  const segmentSummary = props.hasSegmentDetails
    ? summarizeChartSegments(props.segments, props.durationBudget, props.totalReplays, props.totalCharts)
    : undefined;
  const rejectedLowAccuracy = dimensionRejectionTotal(
    props.dimensions,
    props.durationBudget,
    props.windowMs,
    'rejected_low_accuracy',
    props.allDurations,
  );
  const rejectedUnavailableAccuracy = dimensionRejectionTotal(
    props.dimensions,
    props.durationBudget,
    props.windowMs,
    'rejected_unavailable_accuracy',
    props.allDurations,
  );
  const shownSegments = segmentSummary?.fragmentCount ?? props.totalSegments;
  const selectedSegments = segmentSummary?.selectedFragmentCount ?? props.selectedSegments;
  const budgetExcludedSegments = selectedSegments === undefined || shownSegments === undefined
    ? undefined
    : Math.max(0, shownSegments - selectedSegments);
  const replayCount = segmentSummary?.replayCount ?? props.totalReplays;
  const chartCount = segmentSummary?.chartCount ?? props.totalCharts;
  const sourceSummary = segmentSummary?.sourceSummary;
  const allReasons = Object.entries(props.exclusions);
  const reasonList = allReasons.slice(0, 2);
  return (
    <div className="chart-panel">
      <header className="chart-panel-title"><span>{props.icon}</span><strong>{props.title}</strong></header>
      <div className="chart-render">{props.children}</div>
      <div className="chart-meta">
        <div className="chart-meta-stats">
          <span><b>{props.durationLabel ?? DURATION_NAMES[props.durationBudget]}</b>时长</span>
          <span><b>M {props.windowMs} ms</b>ACC 判窗</span>
          <span><b>{props.fusionLabel}</b>融合</span>
          <span><b>{formatCount(shownSegments)}</b> ACC 合格候选片段</span>
          {selectedSegments !== undefined && <span><b>{formatCount(selectedSegments)}</b> 预算入选片段</span>}
          <span><b>{formatCount(replayCount)}</b> 次回放</span>
          <span><b>{formatCount(chartCount)}</b> 张谱面</span>
          {props.coverageWarnings > 0 && <span><b>{props.coverageWarnings}</b> 维度数据不足</span>}
        </div>
        <details className="chart-calculation-details">
          <summary>筛选明细与数据来源</summary>
          {((props.accuracyFilteredOut ?? 0) > 0 || budgetExcludedSegments !== undefined && budgetExcludedSegments > 0 || rejectedLowAccuracy !== undefined || rejectedUnavailableAccuracy !== undefined) && <div className="chart-meta-stats">
          {(props.accuracyFilteredOut ?? 0) > 0 && <span><b>{formatCount(props.accuracyFilteredOut)}</b> 因当前 ACC 筛选隐藏</span>}
            {budgetExcludedSegments !== undefined && budgetExcludedSegments > 0 && <span><b>{formatCount(budgetExcludedSegments)}</b> 难度预算未入选</span>}
            {rejectedLowAccuracy !== undefined && <span><b>{formatCount(rejectedLowAccuracy)}</b> 低于分析 ACC 门槛</span>}
            {rejectedUnavailableAccuracy !== undefined && <span><b>{formatCount(rejectedUnavailableAccuracy)}</b> ACC 无法计算</span>}
          </div>}
          {sourceSummary && <div className="chart-source-note">来源：{sourceSummary}</div>}
          <div className="chart-filter-note">
            <Info size={16} aria-hidden="true" />
            <span>{[
              props.coverageWarnings ? `${props.coverageWarnings} 个维度覆盖率低于 90%` : '',
              props.allDurations
                ? '拒绝量按维度与时长层累计；长片段跨常规和耐力层重复计数'
                : 'ACC 拒绝量按所选维度逐项汇总，重叠标签间可能重复计数',
              reasonList.length ? `分析全局排除：${reasonList.map(([name, count]) => `${name} ${formatCount(count)} ${props.exclusionUnits?.[name] || '项'}`).join(' · ')}${allReasons.length > reasonList.length ? ` · 另有 ${allReasons.length - reasonList.length} 项，见排除记录` : ''}` : '分析级排除：当前无排除项',
            ].filter(Boolean).join(' · ')}</span>
          </div>
        </details>
      </div>
    </div>
  );
}

export function ChartEmpty() {
  return <div className="chart-empty"><BarChart3 size={24} /><strong>当前筛选下没有维度数据</strong><span>请切换范围或层级，或检查分析结果字段。</span></div>;
}

export function ChartView({ option, height }: { option: object; height: number }) {
  return (
    <Suspense fallback={<div className="chart-loading"><LoaderCircle className="spin" size={18} /> 正在加载图表组件…</div>}>
      <EChart option={option} height={height} />
    </Suspense>
  );
}
