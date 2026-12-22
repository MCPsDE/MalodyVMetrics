import type { DimensionRecord, SegmentHeatmapCell, SegmentRecord, SegmentScatterBin } from './types';
import {
  dimensionScore,
  durationMatches,
  DURATION_NAMES,
  SCOPE_COLORS,
  type FusionFilter,
  type TimeFilter,
} from './resultViewUtils';

const chartBase = {
  animationDuration: 400,
  textStyle: { fontFamily: '"Segoe UI", "Microsoft YaHei UI", sans-serif', color: '#65718a' },
  tooltip: {
    trigger: 'item',
    backgroundColor: '#172137',
    borderWidth: 1,
    textStyle: { color: '#fff', fontSize: 14 },
    confine: true,
    triggerOn: 'mousemove|click',
    extraCssText: 'border-radius:12px;',
  },
};

function selectedFusions(filter: FusionFilter): string[] {
  return filter === 'compare' ? ['weighted', 'recomputed'] : [filter];
}

function fusionLabel(value: string): string {
  if (value === 'weighted') return '片段加权';
  if (value === 'recomputed') return '拼接重算';
  return '自定义融合';
}

function scoreDomain(scores: Array<number | undefined>): { min: number; max: number } {
  const finiteScores = scores.filter((score): score is number => score !== undefined && Number.isFinite(score));
  if (!finiteScores.length) return { min: 0, max: 1 };

  const minScore = Math.min(0, ...finiteScores);
  const maxScore = Math.max(0, ...finiteScores);
  const range = maxScore - minScore;
  if (range === 0) return { min: -1, max: 1 };

  const padding = range * 0.06;
  return {
    min: minScore < 0 ? minScore - padding : 0,
    max: maxScore > 0 ? maxScore + padding : 0,
  };
}

export function radarOption(
  dimensions: DimensionRecord[],
  period: TimeFilter,
  windowMs: number,
  fusion: FusionFilter,
  compact: boolean,
) {
  const fusions = selectedFusions(fusion);
  const denseDimensions = dimensions.length > 10;
  const crowdedDimensions = dimensions.length > 14;
  const domain = scoreDomain(dimensions.flatMap((dimension) =>
    fusions.map((fusionMode) => dimensionScore(dimension, period, windowMs, fusionMode)),
  ));
  const indicators = dimensions.map((dimension) => ({ name: dimension.label, ...domain }));
  return {
    ...chartBase,
    tooltip: { ...chartBase.tooltip, trigger: 'item' },
    legend: fusions.length > 1
      ? { bottom: 0, itemWidth: 14, itemHeight: 10, textStyle: { color: '#78839a', fontSize: 14 } }
      : undefined,
    radar: {
      center: ['50%', fusions.length > 1 ? '44%' : '48%'],
      radius: compact
        ? (dimensions.length > 12 ? '40%' : denseDimensions ? '44%' : dimensions.length > 6 ? '48%' : '54%')
        : (dimensions.length > 18 ? '56%' : denseDimensions ? '60%' : dimensions.length > 8 ? '64%' : '68%'),
      indicator: indicators.length ? indicators : [{ name: '暂无维度', max: 10 }],
      axisName: {
        color: '#68738b', fontSize: 14, lineHeight: 18,
        width: compact ? 84 : 116, overflow: crowdedDimensions ? 'truncate' : 'break',
      },
      axisNameGap: denseDimensions ? 8 : 12,
      splitNumber: 4,
      axisLine: { lineStyle: { color: '#e8ebf2' } },
      splitLine: { lineStyle: { color: '#e8ebf2' } },
      splitArea: { areaStyle: { color: ['#fff', '#f8f9fc'] } },
    },
    series: fusions.map((item, index) => ({
      name: fusionLabel(item),
      type: 'radar',
      data: [{
        value: dimensions.map((dimension) => dimensionScore(dimension, period, windowMs, item) ?? null),
        name: fusionLabel(item),
        symbol: index ? 'diamond' : 'circle',
        symbolSize: 6,
        lineStyle: { color: index ? '#54779b' : '#386da4', width: 2.5, type: index ? 'dashed' : 'solid' },
        itemStyle: { color: index ? '#28ae92' : '#716fe7' },
        areaStyle: { color: index ? 'rgba(40,174,146,.10)' : 'rgba(113,111,231,.14)' },
      }],
    })),
  };
}

export function rankOption(
  dimensions: DimensionRecord[],
  period: TimeFilter,
  windowMs: number,
  fusion: FusionFilter,
) {
  const fusions = selectedFusions(fusion);
  const sorted = [...dimensions].sort((a, b) =>
    (dimensionScore(a, period, windowMs, fusions[0]) ?? 0)
      - (dimensionScore(b, period, windowMs, fusions[0]) ?? 0),
  );
  const domain = scoreDomain(sorted.flatMap((dimension) =>
    fusions.map((fusionMode) => dimensionScore(dimension, period, windowMs, fusionMode)),
  ));
  return {
    ...chartBase,
    grid: { left: 166, right: sorted.length > 12 ? 62 : 42, top: fusions.length > 1 ? 46 : 20, bottom: 24 },
    legend: fusions.length > 1
      ? { top: 0, itemWidth: 14, itemHeight: 10, textStyle: { color: '#78839a', fontSize: 14 } }
      : undefined,
    tooltip: { ...chartBase.tooltip, trigger: 'axis', axisPointer: { type: 'shadow' } },
    dataZoom: sorted.length > 12
      ? [
          { type: 'inside', yAxisIndex: 0, filterMode: 'empty' },
          { type: 'slider', yAxisIndex: 0, width: 12, right: 8, top: 46, bottom: 25, borderColor: '#eaedf3', fillerColor: 'rgba(113,111,231,.12)', handleStyle: { color: '#7778de' } },
        ]
      : [],
    xAxis: { type: 'value', ...domain, splitLine: { lineStyle: { color: '#eff1f6' } }, axisLabel: { color: '#8a93a7', fontSize: 14 }, axisLine: { show: false } },
    yAxis: {
      type: 'category', data: sorted.map((item) => item.label),
      axisLine: { show: false }, axisTick: { show: false }, tooltip: { show: true },
      axisLabel: { color: '#536078', width: 144, overflow: 'truncate', ellipsis: '…', fontSize: 14 },
    },
    series: fusions.map((fusionMode, index) => ({
      name: fusionLabel(fusionMode),
      type: 'bar',
      barMaxWidth: fusions.length > 1 ? 9 : 18,
      barGap: '35%',
      data: sorted.map((item) => {
        const value = dimensionScore(item, period, windowMs, fusionMode);
        return {
          value: value ?? null,
          itemStyle: {
            color: index ? '#2eaf91' : SCOPE_COLORS[item.scope.toUpperCase()] || '#6f75ed',
            borderRadius: value !== undefined && value < 0 ? [5, 0, 0, 5] : [0, 5, 5, 0],
            borderType: index ? 'dashed' : 'solid',
            borderWidth: index ? 1 : 0,
            opacity: index ? .75 : 1,
          },
          label: value !== undefined && value < 0 ? { position: 'left' } : undefined,
        };
      }),
      label: {
        show: fusions.length === 1,
        position: 'right',
        color: '#384e67',
        fontSize: 14,
        formatter: ({ value }: { value: number | null }) => typeof value === 'number' && Number.isFinite(value) ? value.toFixed(2) : '',
      },
    })),
  };
}

export function columnOption(dimensions: DimensionRecord[], windowMs: number, fusion: FusionFilter) {
  const plotted = dimensions;
  const periods: TimeFilter[] = ['burst', 'regular', 'endurance'];
  const fusions = selectedFusions(fusion);
  const domain = scoreDomain(plotted.flatMap((dimension) =>
    fusions.flatMap((fusionMode) => periods.map((period) => dimensionScore(dimension, period, windowMs, fusionMode))),
  ));
  const series = fusions.flatMap((fusionMode) => periods.map((period, index) => ({
    name: fusions.length > 1 ? `${DURATION_NAMES[period]} · ${fusionLabel(fusionMode)}` : DURATION_NAMES[period],
    type: 'bar',
    barMaxWidth: fusions.length > 1 ? 12 : 18,
    itemStyle: {
      color: (['#8b8cf0', '#6f75e6', '#4e58c5'][index] as string),
      borderRadius: [4, 4, 0, 0],
      borderType: fusionMode === 'recomputed' ? 'dashed' : 'solid',
      borderWidth: fusionMode === 'recomputed' ? 1 : 0,
      opacity: fusionMode === 'recomputed' ? 0.72 : 1,
    },
    data: plotted.map((dimension) => {
      const value = dimensionScore(dimension, period, windowMs, fusionMode);
      return {
        value: value ?? null,
        itemStyle: { borderRadius: value !== undefined && value < 0 ? [0, 0, 4, 4] : [4, 4, 0, 0] },
      };
    }),
  })));
  return {
    ...chartBase,
    grid: { left: 52, right: 22, top: fusions.length > 1 ? 58 : 32, bottom: plotted.length > 14 ? 124 : 100 },
    legend: { top: 0, textStyle: { color: '#78839a', fontSize: 14 }, itemWidth: 14, itemHeight: 10 },
    tooltip: { ...chartBase.tooltip, trigger: 'axis', axisPointer: { type: 'shadow' } },
    xAxis: {
      type: 'category', data: plotted.map((dimension) => dimension.label), tooltip: { show: true },
      axisLabel: {
        rotate: 30, color: '#748098', interval: plotted.length > 12 ? 'auto' : 0,
        fontSize: 14, hideOverlap: true, width: 118, overflow: 'truncate', ellipsis: '…',
      },
      axisLine: { lineStyle: { color: '#e7eaf1' } }, axisTick: { show: false },
    },
    yAxis: { type: 'value', ...domain, splitLine: { lineStyle: { color: '#eff1f6' } }, axisLabel: { color: '#8a93a7', fontSize: 14 } },
    dataZoom: plotted.length > 14
      ? [
          { type: 'inside', xAxisIndex: 0, filterMode: 'empty' },
          { type: 'slider', xAxisIndex: 0, height: 12, bottom: 4, borderColor: '#eaedf3', fillerColor: 'rgba(113,111,231,.12)', handleStyle: { color: '#7778de' } },
        ]
      : [],
    series,
  };
}

export function heatmapOption(dimensions: DimensionRecord[], segments: SegmentRecord[]) {
  const periods: TimeFilter[] = ['burst', 'regular', 'endurance'];
  const axes = periods.map((period) => DURATION_NAMES[period]);
  const dimensionIndexes = new Map(dimensions.map((dimension, index) => [dimension.id, index]));
  const aggregates = Array.from(
    { length: dimensions.length * periods.length },
    () => ({ weightedAccuracy: 0, durationSeconds: 0, sampleCount: 0 }),
  );
  for (const segment of segments) {
    const dimensionIndex = dimensionIndexes.get(segment.dimension_id || '');
    if (dimensionIndex === undefined) continue;
    for (let periodIndex = 0; periodIndex < periods.length; periodIndex += 1) {
      if (!durationMatches(segment.duration_seconds, periods[periodIndex], segment.duration_class)) continue;
      const aggregate = aggregates[dimensionIndex * periods.length + periodIndex];
      aggregate.weightedAccuracy += segment.accuracy * segment.duration_seconds;
      aggregate.durationSeconds += segment.duration_seconds;
      aggregate.sampleCount += 1;
    }
  }
  const values: Array<[number, number, number, number]> = [];
  for (let dimensionIndex = 0; dimensionIndex < dimensions.length; dimensionIndex += 1) {
    for (let periodIndex = 0; periodIndex < periods.length; periodIndex += 1) {
      const aggregate = aggregates[dimensionIndex * periods.length + periodIndex];
      if (aggregate.durationSeconds > 0) {
        values.push([
          periodIndex,
          dimensionIndex,
          aggregate.weightedAccuracy / aggregate.durationSeconds,
          aggregate.sampleCount,
        ]);
      }
    }
  }
  return {
    ...chartBase,
    grid: { left: 158, right: dimensions.length > 12 ? 62 : 45, top: 18, bottom: 70 },
    tooltip: {
      ...chartBase.tooltip,
      position: 'top',
      formatter: (params: { value: [number, number, number, number] }) =>
        `${dimensions[params.value[1]]?.label}<br/>${axes[params.value[0]]}: `
        + `<b>${params.value[2].toFixed(1)}% 时长加权平均 ACC</b><br/>ACC 合格片段：${params.value[3]}`,
    },
    xAxis: { type: 'category', data: axes, splitArea: { show: true, areaStyle: { color: ['#f2f7fc', '#e7eff7'] } }, axisLabel: { color: '#748098', fontSize: 14 }, axisLine: { show: false }, axisTick: { show: false } },
    yAxis: {
      type: 'category', data: dimensions.map((dimension) => dimension.label),
      splitArea: { show: true, areaStyle: { color: ['#f2f7fc', '#e7eff7'] } },
      tooltip: { show: true },
      axisLabel: { color: '#65718a', width: 138, overflow: 'truncate', ellipsis: '…', fontSize: 14 },
      axisLine: { show: false }, axisTick: { show: false },
    },
    visualMap: { min: 90, max: 100, calculable: false, orient: 'horizontal', left: 'center', bottom: 8, itemWidth: 110, itemHeight: 10, text: ['100%', '90%'], textStyle: { color: '#8791a4', fontSize: 14 }, inRange: { color: ['#e7eff7', '#d6e4f1', '#c1d5e7', '#a9c4dd', '#8faecb'] } },
    dataZoom: dimensions.length > 12
      ? [
          { type: 'inside', xAxisIndex: 0, yAxisIndex: 0, filterMode: 'empty' },
          { type: 'slider', yAxisIndex: 0, width: 12, right: 8, top: 18, bottom: 65, borderColor: '#eaedf3', fillerColor: 'rgba(113,111,231,.12)', handleStyle: { color: '#7778de' } },
        ]
      : [],
    series: [{
      name: '时长加权平均 ACC',
      type: 'heatmap',
      data: values,
      label: {
        show: dimensions.length < 12, color: '#233950', fontSize: 14, fontWeight: '600',
        formatter: ({ value }: { value: [number, number, number, number] }) => `${value[2].toFixed(1)}%`,
      },
      itemStyle: { borderColor: '#526b87', borderWidth: 1 },
      emphasis: { itemStyle: { shadowBlur: 8, shadowColor: 'rgba(30,45,75,.25)' } },
    }],
  };
}

export function heatmapAggregateOption(dimensions: DimensionRecord[], cells: SegmentHeatmapCell[]) {
  const periods: TimeFilter[] = ['burst', 'regular', 'endurance'];
  const axes = periods.map((period) => DURATION_NAMES[period]);
  const dimensionIndexes = new Map(dimensions.map((dimension, index) => [dimension.id, index]));
  const values: Array<[number, number, number, number, number]> = [];
  for (const cell of cells) {
    const dimensionIndex = dimensionIndexes.get(cell.dimension_id);
    if (dimensionIndex === undefined) continue;
    const periodIndex = periods.indexOf(cell.duration_class as TimeFilter);
    if (periodIndex < 0 || cell.duration_seconds <= 0) continue;
    values.push([
      periodIndex,
      dimensionIndex,
      cell.weighted_accuracy,
      cell.sample_count,
      cell.duration_seconds,
    ]);
  }
  return {
    ...chartBase,
    grid: { left: 158, right: dimensions.length > 12 ? 62 : 45, top: 18, bottom: 70 },
    tooltip: {
      ...chartBase.tooltip,
      position: 'top',
      formatter: (params: { value: [number, number, number, number, number] }) =>
        `${dimensions[params.value[1]]?.label}<br/>${axes[params.value[0]]}: `
        + `<b>${params.value[2].toFixed(1)}% 时长加权平均 ACC</b><br/>`
        + `片段 ${params.value[3]} · 合计时长 ${params.value[4].toFixed(1)} 秒`,
    },
    xAxis: { type: 'category', data: axes, splitArea: { show: true, areaStyle: { color: ['#f2f7fc', '#e7eff7'] } }, axisLabel: { color: '#748098', fontSize: 14 }, axisLine: { show: false }, axisTick: { show: false } },
    yAxis: {
      type: 'category', data: dimensions.map((dimension) => dimension.label),
      splitArea: { show: true, areaStyle: { color: ['#f2f7fc', '#e7eff7'] } },
      tooltip: { show: true },
      axisLabel: { color: '#65718a', width: 138, overflow: 'truncate', ellipsis: '…', fontSize: 14 },
      axisLine: { show: false }, axisTick: { show: false },
    },
    visualMap: { min: 90, max: 100, calculable: false, orient: 'horizontal', left: 'center', bottom: 8, itemWidth: 110, itemHeight: 10, text: ['100%', '90%'], textStyle: { color: '#8791a4', fontSize: 14 }, inRange: { color: ['#e7eff7', '#d6e4f1', '#c1d5e7', '#a9c4dd', '#8faecb'] } },
    dataZoom: dimensions.length > 12
      ? [
          { type: 'inside', xAxisIndex: 0, yAxisIndex: 0, filterMode: 'empty' },
          { type: 'slider', yAxisIndex: 0, width: 12, right: 8, top: 18, bottom: 65, borderColor: '#eaedf3', fillerColor: 'rgba(113,111,231,.12)', handleStyle: { color: '#7778de' } },
        ]
      : [],
    series: [{
      name: '时长加权平均 ACC',
      type: 'heatmap',
      data: values,
      label: {
        show: dimensions.length < 12, color: '#233950', fontSize: 14, fontWeight: '600',
        formatter: ({ value }: { value: [number, number, number, number, number] }) => `${value[2].toFixed(1)}%`,
      },
      itemStyle: { borderColor: '#526b87', borderWidth: 1 },
      emphasis: { itemStyle: { shadowBlur: 8, shadowColor: 'rgba(30,45,75,.25)' } },
    }],
  };
}

export function scatterOption(segments: SegmentRecord[]) {
  const pointsByScope: Record<'RC' | 'LN', Array<SegmentRecord & { value: number[] }>> = {
    RC: [],
    LN: [],
  };
  for (const segment of segments) {
    const scope = segment.scope.toUpperCase();
    if (scope !== 'RC' && scope !== 'LN') continue;
    pointsByScope[scope].push({
      ...segment,
      value: [segment.difficulty, segment.accuracy, segment.duration_seconds],
    });
  }
  return {
    ...chartBase,
    grid: { left: 64, right: 28, top: 30, bottom: 62 },
    legend: { top: 0, right: 10, data: ['RC', 'LN'], itemWidth: 14, itemHeight: 10, textStyle: { color: '#758098', fontSize: 14 } },
    tooltip: {
      ...chartBase.tooltip,
      formatter: (params: { data: SegmentRecord & { value: number[] } }) => {
        const point = params.data;
        return `<b>${point.category}</b><br/>类型：${point.scope}<br/>难度：${point.difficulty.toFixed(2)}<br/>片段 ACC：${point.accuracy.toFixed(1)}%<br/>片段时长：${point.duration_seconds.toFixed(1)}s<br/>${point.replay_name || ''}`;
      },
    },
    dataZoom: [{ type: 'inside', filterMode: 'none' }, { type: 'slider', height: 18, bottom: 8, borderColor: '#eaedf3', fillerColor: 'rgba(113,111,231,.12)', handleStyle: { color: '#7778de' } }],
    xAxis: { type: 'value', name: '片段难度 RC / LN', nameLocation: 'middle', nameGap: 34, min: 'dataMin', max: 'dataMax', splitLine: { lineStyle: { color: '#eff1f6' } }, axisLabel: { color: '#8993a8', fontSize: 14 }, nameTextStyle: { color: '#65718a', fontSize: 14 } },
    yAxis: { type: 'value', name: '片段 ACC (%)', min: 90, max: 100, splitLine: { lineStyle: { color: '#eff1f6' } }, axisLabel: { color: '#8993a8', fontSize: 14, formatter: '{value}%' }, nameTextStyle: { color: '#65718a', fontSize: 14 } },
    series: (['RC', 'LN'] as const).map((scope) => ({
      name: scope,
      type: 'scatter',
      symbol: scope === 'RC' ? 'circle' : 'diamond',
      symbolSize: (value: number[]) => Math.max(7, Math.min(16, 5 + (value[2] || 8) / 4)),
      itemStyle: { color: SCOPE_COLORS[scope], opacity: 0.78, borderColor: '#fff', borderWidth: 1 },
      progressive: 1000,
      progressiveThreshold: 2000,
      animation: false,
      data: pointsByScope[scope],
    })),
  };
}

export function scatterAggregateOption(bins: SegmentScatterBin[]) {
  const pointsByScope: Record<'RC' | 'LN', Array<{
    value: number[];
    scope: string;
    difficulty_center: number;
    accuracy_center: number;
    sample_count: number;
    duration_seconds: number;
  }>> = { RC: [], LN: [] };
  for (const bin of bins) {
    const scope = bin.scope.toUpperCase();
    if (scope !== 'RC' && scope !== 'LN') continue;
    pointsByScope[scope].push({
      value: [bin.difficulty_center, bin.accuracy_center, bin.sample_count, bin.duration_seconds],
      ...bin,
    });
  }
  return {
    ...chartBase,
    grid: { left: 64, right: 28, top: 30, bottom: 62 },
    legend: { top: 0, right: 10, data: ['RC', 'LN'], itemWidth: 14, itemHeight: 10, textStyle: { color: '#758098', fontSize: 14 } },
    tooltip: {
      ...chartBase.tooltip,
      formatter: (params: { data: { scope: string; difficulty_center: number; accuracy_center: number; sample_count: number; duration_seconds: number } }) => {
        const point = params.data;
        return `<b>${point.scope} 难度–ACC 分箱中心</b><br/>难度中心：${point.difficulty_center.toFixed(2)}`
          + `<br/>ACC 中心：${point.accuracy_center.toFixed(1)}%<br/>片段数：${point.sample_count}`
          + `<br/>总时长：${point.duration_seconds.toFixed(1)}s`;
      },
    },
    dataZoom: [{ type: 'inside', filterMode: 'none' }, { type: 'slider', height: 18, bottom: 8, borderColor: '#eaedf3', fillerColor: 'rgba(113,111,231,.12)', handleStyle: { color: '#7778de' } }],
    xAxis: { type: 'value', name: '片段难度 RC / LN', nameLocation: 'middle', nameGap: 34, min: 'dataMin', max: 'dataMax', splitLine: { lineStyle: { color: '#eff1f6' } }, axisLabel: { color: '#8993a8', fontSize: 14 }, nameTextStyle: { color: '#65718a', fontSize: 14 } },
    yAxis: { type: 'value', name: '片段 ACC (%)', min: 90, max: 100, splitLine: { lineStyle: { color: '#eff1f6' } }, axisLabel: { color: '#8993a8', fontSize: 14, formatter: '{value}%' }, nameTextStyle: { color: '#65718a', fontSize: 14 } },
    series: (['RC', 'LN'] as const).map((scope) => ({
      name: scope,
      type: 'scatter',
      symbol: scope === 'RC' ? 'circle' : 'diamond',
      symbolSize: (value: number[]) => Math.max(8, Math.min(28, 6 + Math.sqrt(value[2] || 0))),
      itemStyle: { color: SCOPE_COLORS[scope], opacity: 0.8, borderColor: '#fff', borderWidth: 1 },
      progressive: 1000,
      progressiveThreshold: 2000,
      animation: false,
      data: pointsByScope[scope],
    })),
  };
}
