import { useEffect, useMemo, useState } from 'react';
import {
  Activity,
  AlertCircle,
  ArrowDownUp,
  BarChart3,
  ChevronDown,
  Clock3,
  Database,
  GitBranch,
  Radar,
  ShieldCheck,
  SlidersHorizontal,
} from 'lucide-react';
import AnalysisFlowWorkspace from '../flow/AnalysisFlowWorkspace';
import SegmentExplorer from '../SegmentExplorer';
import ResultSummary from '../ResultSummary';
import { ChartEmpty, ChartPanel, ChartView, RadarDimensionPicker } from '../ResultChartComponents';
import {
  columnOption,
  heatmapAggregateOption,
  heatmapOption,
  radarOption,
  rankOption,
  scatterAggregateOption,
  scatterOption,
} from '../resultChartOptions';
import {
  dimensionScore,
  durationMatches,
  DURATION_NAMES,
  formatCount,
  type FusionFilter,
  type TimeFilter,
} from '../resultViewUtils';
import type { AnalysisResult, SegmentChartData, SegmentSortDirection, SegmentSortKey } from '../types';
import { getAnalysisSegmentChartData, getAnalysisSegments } from '../api';
import { ChoiceButton, ControlGroup, InlineError } from './WorkspacePrimitives';
import {
  DIMENSION_NAMES,
  dimensionCoverage,
  levelMatches,
  type ChartMode,
  type LevelFilter,
  type ScopeFilter,
} from './resultExplorerSupport';
import { ACCURACY_WINDOW_NAMES, formatNumber, normalizePercent, numeric, objectOf } from './workspaceViewUtils';

type MissWindow = 50 | 100 | 200;

export type ResultExplorerProps = {
  result: AnalysisResult;
  isExample: boolean;
  onOpenScan: () => void;
  onClearExample: () => void;
};

export function ResultExplorer(props: ResultExplorerProps) {
  const { result } = props;
  const [scope, setScope] = useState<ScopeFilter>('全部');
  const [level, setLevel] = useState<LevelFilter>('major');
  const [selectedParentId, setSelectedParentId] = useState('');
  const [period, setPeriod] = useState<TimeFilter>('regular');
  const resultConfiguration = objectOf(result.configuration);
  const resultSnapshot = objectOf(result.configuration_snapshot);
  const resultModuleSelection = objectOf(resultSnapshot.module_selection ?? resultConfiguration.module_selection);
  const usesBuiltinBaka = resultModuleSelection.rc_accuracy === 'baka-lower'
    && resultModuleSelection.ln_accuracy === 'baka-e-lower';
  const sourceRules = objectOf(resultSnapshot.source_rules);
  const sourceRuleSummary = Object.entries(sourceRules).map(([source, rawRule]) => {
    const rule = objectOf(rawRule);
    const sourceName = source === 'malody' ? 'MalodyV' : source === 'osu' ? 'osu!mania' : source;
    const version = typeof rule.timing_delta_rule === 'string' ? rule.timing_delta_rule : 'custom rule';
    return `${sourceName}: ${version}`;
  });
  const resultParameters = objectOf(resultConfiguration.parameters);
  const snapshotParameters = objectOf(resultSnapshot.parameters);
  const rawMissWindows = resultParameters.miss_windows_ms
    ?? resultConfiguration.miss_windows_ms
    ?? snapshotParameters.miss_windows_ms;
  const configuredMissWindows = normalizeMissWindows(rawMissWindows);
  const storedMissWindows = useMemo(() => storedWindowsForResult(result), [result]);
  const [discoveredWindows, setDiscoveredWindows] = useState<MissWindow[]>([]);
  const windowMetadataKnown = configuredMissWindows.length > 0 || storedMissWindows.length > 0 || discoveredWindows.length > 0;
  const availableWindows = configuredMissWindows.length
    ? configuredMissWindows
    : storedMissWindows.length
      ? storedMissWindows
      : discoveredWindows;
  const windowSource = configuredMissWindows.length
    ? '分析配置'
    : storedMissWindows.length
      ? '已保存数据'
      : discoveredWindows.length
        ? '已保存数据'
        : '读取中';
  const defaultWindow = availableWindows.includes(100) ? 100 : availableWindows[0] ?? 100;
  const [selectedWindowMs, setSelectedWindowMs] = useState<number>(defaultWindow);
  const windowMs = availableWindows.includes(selectedWindowMs as MissWindow) ? selectedWindowMs : defaultWindow;
  const [minAccuracy, setMinAccuracy] = useState(90);
  const [fusion, setFusion] = useState<FusionFilter>('weighted');
  const [chartMode, setChartMode] = useState<ChartMode>('radar');
  const [radarSelectedDimensionIds, setRadarSelectedDimensionIds] = useState<string[] | null>(null);
  const [segmentSearch, setSegmentSearch] = useState('');
  const [selectedSegmentId, setSelectedSegmentId] = useState('');
  const [currentReplayTarget, setCurrentReplayTarget] = useState<{ id: string; name: string } | null>(null);
  const [showCompare, setShowCompare] = useState(false);
  const [compact, setCompact] = useState(() => typeof window !== 'undefined' && window.innerWidth < 560);
  const [pagedSegments, setPagedSegments] = useState(result.segments);
  const [segmentTotal, setSegmentTotal] = useState<number | null>(result.segments.length);
  const [segmentHasMore, setSegmentHasMore] = useState(false);
  const [segmentPageBusy, setSegmentPageBusy] = useState(false);
  const [segmentPageError, setSegmentPageError] = useState('');
  const [segmentRetryToken, setSegmentRetryToken] = useState(0);
  const [segmentRequestStartedAt, setSegmentRequestStartedAt] = useState<number | null>(null);
  const [segmentLoadingSeconds, setSegmentLoadingSeconds] = useState(0);
  const [segmentOffset, setSegmentOffset] = useState(0);
  const [segmentSortKey, setSegmentSortKey] = useState<SegmentSortKey>('score');
  const [segmentSortDirection, setSegmentSortDirection] = useState<SegmentSortDirection>('desc');
  const [chartData, setChartData] = useState<SegmentChartData | null>(null);
  const [chartDataBusy, setChartDataBusy] = useState(false);
  const [chartDataError, setChartDataError] = useState('');
  const needsSegmentChartData = chartMode === 'heatmap' || chartMode === 'scatter';
  const aggregatedChartData = needsSegmentChartData ? chartData : null;
  const segmentPageSize = 160;

  useEffect(() => {
    const updateCompact = () => setCompact(window.innerWidth < 560);
    window.addEventListener('resize', updateCompact);
    return () => window.removeEventListener('resize', updateCompact);
  }, []);

  useEffect(() => {
    if (props.isExample || !result.analysis_id) {
      const start = Math.min(segmentOffset, Math.max(0, result.segments.length - 1));
      setPagedSegments(result.segments.slice(start, start + segmentPageSize));
      setSegmentTotal(result.segments.length);
      setSegmentHasMore(false);
      setSegmentPageBusy(false);
      setSegmentPageError('');
      setSegmentRequestStartedAt(null);
      setSegmentLoadingSeconds(0);
      return;
    }
    if (chartMode !== 'table') {
      setPagedSegments([]);
      setSegmentTotal(0);
      setSegmentHasMore(false);
      setSegmentPageBusy(false);
      setSegmentPageError('');
      setSegmentRequestStartedAt(null);
      setSegmentLoadingSeconds(0);
      return;
    }
    let active = true;
    const controller = new AbortController();
    setSegmentPageBusy(true);
    setSegmentPageError('');
    setPagedSegments([]);
    setSegmentTotal(null);
    setSegmentHasMore(false);
    const startedAt = Date.now();
    setSegmentRequestStartedAt(startedAt);
    setSegmentLoadingSeconds(0);
    getAnalysisSegments(result.analysis_id, {
      offset: segmentOffset,
      limit: segmentPageSize,
      query: chartMode === 'table' ? segmentSearch : '',
      scope,
      level,
      dimensionId: selectedParentId,
      durationClass: period,
      windowMs: windowMetadataKnown ? windowMs : undefined,
      minAccuracy,
      sortBy: segmentSortKey,
      sortDirection: segmentSortDirection,
      signal: controller.signal,
    }).then((page) => {
      if (!active) return;
      setPagedSegments(page.items);
      setSegmentTotal(page.total);
      setSegmentHasMore(page.has_more);
      setSelectedSegmentId(page.items[0]?.id ?? '');
      if (!windowMetadataKnown) {
        const discovered = [...new Set(page.items.map((item) => item.window_ms)
          .filter((window): window is MissWindow => window === 50 || window === 100 || window === 200))]
          .sort((left, right) => left - right);
        if (discovered.length) {
          setDiscoveredWindows(discovered);
          setSelectedWindowMs(discovered.includes(100) ? 100 : discovered[0]);
        }
      }
    }).catch((error: unknown) => {
      if (active && !controller.signal.aborted) setSegmentPageError(error instanceof Error ? error.message : '片段分页读取失败。');
    }).finally(() => {
      if (active) {
        setSegmentPageBusy(false);
        setSegmentRequestStartedAt(null);
      }
    });
    return () => { active = false; controller.abort(); };
  }, [
    result.analysis_id,
    props.isExample,
    result.segments,
    scope,
    level,
    selectedParentId,
    period,
    windowMs,
    minAccuracy,
    chartMode,
    segmentSearch,
    segmentOffset,
    segmentSortKey,
    segmentSortDirection,
    segmentRetryToken,
    windowMetadataKnown,
  ]);

  useEffect(() => {
    if (!segmentPageBusy || segmentRequestStartedAt === null) return;
    const updateElapsed = () => setSegmentLoadingSeconds(Math.max(0, Math.floor((Date.now() - segmentRequestStartedAt) / 1000)));
    updateElapsed();
    const timer = window.setInterval(updateElapsed, 1000);
    return () => window.clearInterval(timer);
  }, [segmentPageBusy, segmentRequestStartedAt]);

  useEffect(() => {
    if (props.isExample || !result.analysis_id) {
      setChartData(null);
      setChartDataBusy(false);
      setChartDataError('');
      return;
    }
    if (!needsSegmentChartData) {
      setChartDataBusy(false);
      setChartDataError('');
      return;
    }
    let active = true;
    const controller = new AbortController();
    setChartData(null);
    setChartDataBusy(true);
    setChartDataError('');
    getAnalysisSegmentChartData(result.analysis_id, {
      scope,
      level,
      dimensionId: selectedParentId,
      windowMs,
      minAccuracy,
      signal: controller.signal,
    }).then((data) => {
      if (active) setChartData(data);
    }).catch((error: unknown) => {
      if (active && !controller.signal.aborted) setChartDataError(error instanceof Error ? error.message : '图表数据读取失败。');
    }).finally(() => {
      if (active) setChartDataBusy(false);
    });
    return () => { active = false; controller.abort(); };
  }, [result.analysis_id, props.isExample, needsSegmentChartData, scope, level, selectedParentId, windowMs, minAccuracy]);

  function changeSegmentSort(sortKey: SegmentSortKey) {
    setSegmentSortDirection((current) => sortKey === segmentSortKey ? current === 'asc' ? 'desc' : 'asc' : 'desc');
    setSegmentSortKey(sortKey);
    setSegmentOffset(0);
  }

  useEffect(() => {
    if (availableWindows.length && !availableWindows.includes(windowMs as 50 | 100 | 200)) {
      setSelectedWindowMs(availableWindows[0]);
    }
  }, [availableWindows.join(','), windowMs]);

  useEffect(() => {
    setDiscoveredWindows([]);
    setSelectedWindowMs(defaultWindow);
    setSegmentOffset(0);
    setSegmentSearch('');
    setSelectedSegmentId('');
  }, [result.analysis_id]);

  useEffect(() => {
    const configuration = objectOf(result.configuration);
    const selection = objectOf(configuration.module_selection);
    const selected = typeof selection.fusion === 'string' ? selection.fusion : '';
    if (selected && !['weighted-mean', 'recompute-joined'].includes(selected)) {
      setFusion(selected);
    } else if (selected === 'recompute-joined') {
      setFusion('recomputed');
    } else if (selected === 'weighted-mean') {
      setFusion(configuration.compare_fusion === true ? 'compare' : 'weighted');
    }
  }, [result.configuration]);

  const parentDimensions = useMemo(() => result.dimensions.filter((dimension) =>
    dimension.level === 'major'
      && (scope === '全部' || dimension.scope.toUpperCase() === scope),
  ), [result.dimensions, scope]);

  useEffect(() => {
    if (selectedParentId && !parentDimensions.some((dimension) => dimension.id === selectedParentId)) {
      setSelectedParentId('');
    }
  }, [parentDimensions, selectedParentId]);

  const filteredDimensions = useMemo(() => result.dimensions.filter((dimension) =>
    (scope === '全部' || dimension.scope.toUpperCase() === scope)
      && levelMatches(dimension, level)
      && (!selectedParentId || dimension.id === selectedParentId || dimension.parent_id === selectedParentId),
  ), [result.dimensions, scope, level, selectedParentId]);

  useEffect(() => {
    setRadarSelectedDimensionIds(null);
  }, [result.analysis_id, scope, level, selectedParentId]);

  const radarDimensions = useMemo(() => (
    radarSelectedDimensionIds === null
      ? filteredDimensions
      : filteredDimensions.filter((dimension) => radarSelectedDimensionIds.includes(dimension.id))
  ), [filteredDimensions, radarSelectedDimensionIds]);

  function toggleRadarDimension(dimensionId: string) {
    setRadarSelectedDimensionIds((current) => {
      const selected = new Set(current ?? filteredDimensions.map((dimension) => dimension.id));
      if (selected.has(dimensionId)) selected.delete(dimensionId);
      else selected.add(dimensionId);
      return selected.size === filteredDimensions.length ? null : Array.from(selected);
    });
  }

  const segmentCandidates = useMemo(() => {
    const query = segmentSearch.trim().toLowerCase();
    return pagedSegments.filter((segment) => {
      const matchesScope = scope === '全部' || segment.scope.toUpperCase() === scope;
      const segmentLevel = (segment.dimension_level || '').toLowerCase();
      const matchesLevel = level === '全部层级'
        || segmentLevel === level
        || (level === 'total' && segmentLevel === 'overall')
        || (level === 'major' && segmentLevel === 'parent')
        || (level === 'sub' && segmentLevel === 'minor');
      const matchesParent = !selectedParentId
        || segment.dimension_id === selectedParentId
        || segment.parent_id === selectedParentId;
      const matchesPeriod = durationMatches(segment.duration_seconds, period, segment.duration_class);
      const matchesWindow = segment.window_ms === windowMs;
      const matchesQuery = chartMode !== 'table' || !query || `${segment.category} ${segment.replay_name} ${segment.chart_name} ${segment.dimension_id ?? ''}`.toLowerCase().includes(query);
      return matchesScope && matchesLevel && matchesParent && matchesPeriod && matchesWindow && matchesQuery;
    });
  }, [pagedSegments, scope, level, selectedParentId, period, windowMs, segmentSearch, chartMode]);
  const filteredSegments = useMemo(
    () => segmentCandidates.filter((segment) => segment.accuracy >= minAccuracy),
    [segmentCandidates, minAccuracy],
  );

  useEffect(() => {
    if (!filteredSegments.length) {
      setSelectedSegmentId('');
      return;
    }
    if (!filteredSegments.some((segment) => segment.id === selectedSegmentId)) {
      setSelectedSegmentId(filteredSegments[0].id);
    }
  }, [filteredSegments, selectedSegmentId]);

  const heatmapCandidates = useMemo(() => {
    return pagedSegments.filter((segment) => {
      const segmentLevel = (segment.dimension_level || '').toLowerCase();
      const matchesLevel = level === '全部层级'
        || segmentLevel === level
        || (level === 'total' && segmentLevel === 'overall')
        || (level === 'major' && segmentLevel === 'parent')
        || (level === 'sub' && segmentLevel === 'minor');
      const matchesParent = !selectedParentId
        || segment.dimension_id === selectedParentId
        || segment.parent_id === selectedParentId;
      return (scope === '全部' || segment.scope.toUpperCase() === scope)
        && matchesLevel
        && matchesParent
        && segment.window_ms === windowMs;
    });
  }, [pagedSegments, scope, level, selectedParentId, windowMs]);
  const heatmapSegments = useMemo(
    () => heatmapCandidates.filter((segment) => segment.accuracy >= minAccuracy),
    [heatmapCandidates, minAccuracy],
  );

  const scoreForScope = (targetScope: 'RC' | 'LN') => {
    const total = result.dimensions.find((dimension) =>
      (dimension.level === 'total' || dimension.level === 'overall')
        && dimension.scope.toUpperCase() === targetScope,
    );
    return total
      ? dimensionScore(
          total,
          period,
          windowMs,
          fusion === 'compare' ? 'weighted' : fusion,
        )
      : undefined;
  };
  const rcTotalScore = scoreForScope('RC');
  const lnTotalScore = scoreForScope('LN');
  const totalDimensions = result.dimensions.filter((dimension) =>
    (dimension.level === 'total' || dimension.level === 'overall')
      && (scope === '全部' || dimension.scope.toUpperCase() === scope),
  );
  const selectedQuality = totalDimensions.map((dimension) => {
    const quality = objectOf(objectOf(dimension.quality)[period]);
    return objectOf(quality[String(windowMs)]);
  });
  const chartPeriodStats = (aggregatedChartData?.stats_by_duration ?? []).filter((item) =>
    chartMode === 'heatmap' || item.duration_class === period,
  );
  const chartSampleCount = chartPeriodStats.reduce((sum, item) => sum + item.sample_count, 0);
  const chartCandidateCount = chartPeriodStats.reduce((sum, item) => sum + item.candidate_count, 0);
  const chartSelectedCount = chartPeriodStats.reduce((sum, item) => sum + item.selected_count, 0);
  const chartReplayCount = chartPeriodStats.reduce((sum, item) => sum + item.replay_count, 0);
  const chartCount = chartPeriodStats.reduce((sum, item) => sum + item.chart_count, 0);
  const chartHeatmap = (aggregatedChartData?.heatmap ?? []).filter((cell) =>
    filteredDimensions.some((dimension) => dimension.id === cell.dimension_id),
  );
  const chartScatterBins = (aggregatedChartData?.scatter_bins ?? []).filter((bin) =>
    bin.duration_class === period && (scope === '全部' || bin.scope.toUpperCase() === scope),
  );
  const currentEffective = selectedQuality.reduce((sum, metric) => sum + (numeric(metric.effective_seconds) ?? 0), 0);
  const currentTarget = selectedQuality.reduce((sum, metric) => sum + (numeric(metric.target_seconds) ?? 0), 0);
  const effectiveSeconds = currentTarget > 0 ? currentEffective : result.summary.effective_seconds;
  const targetSeconds = currentTarget > 0 ? currentTarget : result.summary.target_seconds;
  const coverage = targetSeconds && targetSeconds > 0
    ? (effectiveSeconds ?? 0) / targetSeconds * 100
    : normalizePercent(result.summary.coverage);
  const isLowCoverage = coverage !== undefined ? coverage < 90 : false;
  const selectedReplayIds = new Set(
    selectedQuality.flatMap((metric) => Array.isArray(metric.selected_replay_ids)
      ? metric.selected_replay_ids.filter((id): id is string => typeof id === 'string')
      : []),
  );
  const selectedChartHashes = new Set(
    selectedQuality.flatMap((metric) => Array.isArray(metric.selected_chart_hashes)
      ? metric.selected_chart_hashes.filter((id): id is string => typeof id === 'string')
      : []),
  );
  const totalSegments = selectedQuality.length
    ? selectedQuality.reduce((sum, metric) => sum + (numeric(metric.selected_segments) ?? 0), 0)
    : result.summary.segment_count ?? result.segments.length;
  const totalReplays = selectedQuality.length > 0
    ? selectedReplayIds.size
    : result.summary.replay_count ?? unique(result.segments.map((segment) => segment.replay_name));
  const totalCharts = selectedQuality.length > 0
    ? selectedChartHashes.size
    : result.summary.chart_count ?? unique(result.segments.map((segment) => segment.chart_name));
  const manuallyAttributedLegacyCount = numeric(result.summary.manually_attributed_legacy_replay_count) ?? 0;

  const chartTabs: { id: ChartMode; label: string; icon: typeof Radar }[] = [
    { id: 'radar', label: '雷达图', icon: Radar },
    { id: 'rank', label: '横向排行', icon: BarChart3 },
    { id: 'columns', label: '分组柱状', icon: ArrowDownUp },
    { id: 'heatmap', label: '类别热图', icon: Database },
    { id: 'scatter', label: '难度–ACC', icon: Activity },
  ];
  const selectedFusionLabel = fusion === 'weighted'
    ? '片段加权'
    : fusion === 'recomputed'
      ? '拼接重算'
      : fusion === 'compare'
        ? '并列比较'
        : '自定义融合';
  const chartPanelSegments = aggregatedChartData
    ? []
    : chartMode === 'heatmap' && props.isExample
      ? heatmapSegments
      : filteredSegments;
  const heatmapReplayCount = unique(heatmapSegments.map((segment) => segment.replay_name));
  const heatmapChartCount = unique(heatmapSegments.map((segment) => segment.chart_name));
  const chartPanelCandidateCount = aggregatedChartData
    ? chartMode === 'heatmap' ? aggregatedChartData.total_count : chartCandidateCount
    : props.isExample
      ? chartMode === 'heatmap' ? heatmapCandidates.length : segmentCandidates.length
      : undefined;
  const chartPanelSampleCount = aggregatedChartData
    ? chartMode === 'heatmap' ? aggregatedChartData.candidate_count : chartSampleCount
    : props.isExample
      ? chartMode === 'heatmap' ? heatmapSegments.length : filteredSegments.length
      : undefined;
  const chartPanelAccuracyFilteredOut = chartPanelCandidateCount !== undefined && chartPanelSampleCount !== undefined
    ? chartPanelCandidateCount - chartPanelSampleCount
    : undefined;
  const chartPanelSelectedCount = aggregatedChartData
    ? chartMode === 'heatmap' ? aggregatedChartData.selected_count : chartSelectedCount
    : undefined;
  const chartPanelReplayCount = aggregatedChartData
    ? chartMode === 'heatmap' ? aggregatedChartData.replay_count : chartReplayCount
    : props.isExample
      ? chartMode === 'heatmap' ? heatmapReplayCount : totalReplays
      : undefined;
  const chartPanelChartCount = aggregatedChartData
    ? chartMode === 'heatmap' ? aggregatedChartData.chart_count : chartCount
    : props.isExample
      ? chartMode === 'heatmap' ? heatmapChartCount : totalCharts
      : undefined;

  useEffect(() => {
    setSegmentOffset(0);
  }, [scope, level, selectedParentId, period, windowMs, minAccuracy, chartMode, segmentSearch, segmentSortKey, segmentSortDirection]);

  useEffect(() => {
    if (props.isExample && chartMode === 'flow') setChartMode('radar');
  }, [props.isExample, chartMode]);

  return (
    <div className="result-workspace">
      <ResultSummary
        playerName={result.player_name}
        analysisId={result.analysis_id}
        createdAt={result.created_at}
        isExample={props.isExample}
        rcScore={formatNumber(rcTotalScore)}
        lnScore={formatNumber(lnTotalScore)}
        period={DURATION_NAMES[period]}
        windowMs={windowMs}
        coverage={coverage}
        exposure={effectiveSeconds !== undefined && targetSeconds !== undefined ? `${formatNumber(effectiveSeconds, 0)} / ${formatNumber(targetSeconds, 0)} 秒` : ''}
        segmentCount={formatCount(totalSegments)}
        replayCount={formatCount(totalReplays)}
        chartCount={formatCount(totalCharts)}
        onOpenScan={props.onOpenScan}
        onClearExample={props.onClearExample}
      />

      {isLowCoverage && (
        <div className="coverage-alert">
          <span className="coverage-alert-icon"><AlertCircle size={17} /></span>
          <div><strong>数据不足 · 覆盖率低于 90%</strong></div>
          <span className="coverage-alert-value">{coverage?.toFixed(0)}%</span>
        </div>
      )}
      {manuallyAttributedLegacyCount > 0 && (
        <div className="coverage-alert legacy-identity-alert">
          <span className="coverage-alert-icon"><AlertCircle size={17} /></span>
          <div>
            <strong>包含人工归属的旧版 .mr 回放</strong>
            <span>{manuallyAttributedLegacyCount} 份回放的玩家身份与判定条件由用户声明；输入重建及文件头判定计数已通过对账。身份声明本身不是文件可验证信息。</span>
          </div>
          <span className="coverage-alert-value">{manuallyAttributedLegacyCount}</span>
        </div>
      )}
      {!result.dimensions.length && (
        <InlineError>分析结果已载入，但没有识别到能力维度。请确认接口返回 dimensions 或 metrics 字段；未使用示例值替代真实结果。</InlineError>
      )}

      <div className={`result-analysis-grid ${chartMode === 'table' ? 'is-best-list' : ''}`}>
      <nav className="result-view-switch" aria-label="玩家结果视图">
        <button className={chartMode !== 'table' && chartMode !== 'flow' ? 'active' : ''} aria-pressed={chartMode !== 'table' && chartMode !== 'flow'} type="button" onClick={() => setChartMode('radar')}><Radar size={16} />能力图表</button>
        <button className={chartMode === 'table' ? 'active' : ''} aria-pressed={chartMode === 'table'} type="button" onClick={() => setChartMode('table')}><SlidersHorizontal size={16} />Best List</button>
        {!props.isExample && <button className={chartMode === 'flow' ? 'active' : ''} aria-pressed={chartMode === 'flow'} type="button" onClick={() => setChartMode('flow')}><GitBranch size={16} />加工流程</button>}
      </nav>
      {chartMode !== 'flow' && <>
      <div className="result-controls surface">
        <div className="control-title"><SlidersHorizontal size={20} /><strong>查看范围</strong></div>
        <div className="control-groups">
          <ControlGroup label="范围">
            {(['全部', 'RC', 'LN'] as const).map((item) => <ChoiceButton key={item} active={scope === item} onClick={() => { setSelectedParentId(''); setScope(item); }}>{item}</ChoiceButton>)}
          </ControlGroup>
          <ControlGroup label="层级">
            {(['全部层级', 'total', 'major', 'sub'] as const).map((item) => (
              <ChoiceButton key={item} active={level === item} onClick={() => { if (item === 'total' || item === 'major') setSelectedParentId(''); setLevel(item); }}>{item === '全部层级' ? item : DIMENSION_NAMES[item]}</ChoiceButton>
            ))}
          </ControlGroup>
          <ControlGroup label="时长">
            {(['burst', 'regular', 'endurance'] as const).map((item) => <ChoiceButton key={item} active={period === item} onClick={() => setPeriod(item)}>{DURATION_NAMES[item]}</ChoiceButton>)}
          </ControlGroup>
          <ControlGroup label="Miss 窗口">
            {availableWindows.map((item) => <ChoiceButton key={item} active={windowMs === item} onClick={() => setSelectedWindowMs(item)}>{item}ms</ChoiceButton>)}
            <span className="window-source-note">{windowSource}</span>
          </ControlGroup>
        </div>
        {(level === 'sub' || level === '全部层级') && parentDimensions.length > 0 && (
          <div className="parent-controls">
            <ControlGroup label="大类导航">
              <ChoiceButton active={!selectedParentId} onClick={() => setSelectedParentId('')}>全部大类</ChoiceButton>
              {parentDimensions.map((dimension) => (
                <ChoiceButton
                  key={dimension.id}
                  active={selectedParentId === dimension.id}
                  onClick={() => {
                    setSelectedParentId(dimension.id);
                    if (level === '全部层级') setLevel('sub');
                  }}
                >
                  {dimension.label}
                </ChoiceButton>
              ))}
            </ControlGroup>
          </div>
        )}
        <details className="advanced-result-filters">
          <summary><SlidersHorizontal size={17} />更多筛选<span>ACC ≥ {minAccuracy}% · {fusion === 'weighted' ? '片段加权' : fusion === 'recomputed' ? '拼接重算' : fusion === 'compare' ? '并列比较' : '自定义融合'}</span></summary>
          <div className="control-groups">
          <ControlGroup label="片段 ACC">
            <ChoiceButton active={minAccuracy === 90} onClick={() => setMinAccuracy(90)}>90%</ChoiceButton>
            <ChoiceButton active={minAccuracy === 95} onClick={() => setMinAccuracy(95)}>95%</ChoiceButton>
            <label className="acc-filter-control" htmlFor="acc-filter">
              <span>{minAccuracy}%+</span>
              <input
                id="acc-filter"
                aria-label="最低 ACC 筛选"
                type="range"
                min="90"
                max="100"
                step="1"
                value={minAccuracy}
                onChange={(event) => setMinAccuracy(Number(event.target.value))}
              />
            </label>
          </ControlGroup>
          <ControlGroup label="维度融合">
            <ChoiceButton active={fusion === 'weighted'} onClick={() => setFusion('weighted')}>片段加权</ChoiceButton>
            <ChoiceButton active={fusion === 'recomputed'} onClick={() => setFusion('recomputed')}>拼接重算</ChoiceButton>
            <ChoiceButton active={fusion === 'compare'} onClick={() => setFusion('compare')}>并列比较</ChoiceButton>
            {!['weighted', 'recomputed', 'compare'].includes(fusion) && (
              <ChoiceButton active onClick={() => setFusion(fusion)}>自定义融合</ChoiceButton>
            )}
          </ControlGroup>
          </div>
        </details>
      </div>

        <details className="result-notes-disclosure"><summary><span>当前视图</span><b>{scope}</b><span>·</span><b>{level === '全部层级' ? level : DIMENSION_NAMES[level]}</b>{selectedParentId && <><span>·</span><b>{parentDimensions.find((dimension) => dimension.id === selectedParentId)?.label}</b></>}<span>·</span><b>{DURATION_NAMES[period]}</b><span>·</span><b>M {windowMs} ms</b><span>·</span><b>ACC ≥ {minAccuracy}%</b><ChevronDown size={15} aria-hidden="true" /></summary><div className="result-notes-heading">统计口径与来源规则</div><div className="result-notes">
        <span><Clock3 size={14} /> 当前选择：{scope} · {level === '全部层级' ? level : DIMENSION_NAMES[level]} · {DURATION_NAMES[period]} · M={windowMs}ms{usesBuiltinBaka ? ` ${ACCURACY_WINDOW_NAMES[windowMs] || ''}` : ''}</span>
        {sourceRuleSummary.map((rule) => <span key={rule}><ShieldCheck size={14} /> 来源规则：{rule}</span>)}
        {fusion === 'compare' && <span><ArrowDownUp size={14} /> 并列模式：图表显示两种融合口径</span>}
      </div>

      </details>
      {chartMode !== 'table' && <section className="surface chart-surface">
        <div className="chart-section-heading">
          <div><h2>能力结构与样本表现</h2></div>
          <span className="chart-data-indicator"><span />{filteredDimensions.length} 个维度</span>
        </div>
        <div className="chart-tabs" role="group" aria-label="结果图表类型">
          {chartTabs.map(({ id, label, icon: Icon }) => (
            <button key={id} aria-pressed={chartMode === id} className={chartMode === id ? 'active' : ''} onClick={() => setChartMode(id)} type="button">
              <Icon size={15} />{label}
            </button>
          ))}
        </div>
        {chartDataError && <InlineError>{chartDataError}</InlineError>}
        {chartDataBusy && <div className="chart-loading">正在按完整分析结果汇总图表数据…</div>}
        <div className="chart-body">
          {chartMode === 'radar' && <ChartPanel title="能力雷达" subTitle={`${scope} · ${level === '全部层级' ? level : DIMENSION_NAMES[level]}`} icon={<Radar size={16} />} dimensions={radarDimensions} segments={chartPanelSegments} accuracyFilteredOut={chartPanelAccuracyFilteredOut} durationBudget={period} windowMs={windowMs} fusionLabel={selectedFusionLabel} hasSegmentDetails={false} totalSegments={chartPanelSampleCount} selectedSegments={chartPanelSelectedCount} totalReplays={chartPanelReplayCount} totalCharts={chartPanelChartCount} coverageWarnings={radarDimensions.filter((item) => (dimensionCoverage(item, period, windowMs) ?? 100) < 90).length} exclusions={result.exclusions} exclusionUnits={result.exclusion_units}>
            <RadarDimensionPicker
              dimensions={filteredDimensions}
              selectedIds={radarSelectedDimensionIds}
              onToggle={toggleRadarDimension}
              onSelectAll={() => setRadarSelectedDimensionIds(null)}
              onClear={() => setRadarSelectedDimensionIds([])}
            />
            {radarDimensions.length ? (
              <ChartView option={radarOption(radarDimensions, period, windowMs, fusion, compact)} height={compact ? 360 : 440} />
            ) : <ChartEmpty />}
          </ChartPanel>}
          {chartMode === 'rank' && <ChartPanel title="能力维度排行" subTitle="横向比较高低与覆盖情况" icon={<BarChart3 size={16} />} dimensions={filteredDimensions} segments={chartPanelSegments} accuracyFilteredOut={chartPanelAccuracyFilteredOut} durationBudget={period} windowMs={windowMs} fusionLabel={selectedFusionLabel} hasSegmentDetails={false} totalSegments={chartPanelSampleCount} selectedSegments={chartPanelSelectedCount} totalReplays={chartPanelReplayCount} totalCharts={chartPanelChartCount} coverageWarnings={filteredDimensions.filter((item) => (dimensionCoverage(item, period, windowMs) ?? 100) < 90).length} exclusions={result.exclusions} exclusionUnits={result.exclusion_units}>
            {filteredDimensions.length ? <ChartView option={rankOption(filteredDimensions, period, windowMs, fusion)} height={Math.max(340, Math.min(660, filteredDimensions.length * 38 + 100))} /> : <ChartEmpty />}
          </ChartPanel>}
          {chartMode === 'columns' && <ChartPanel title="时长类型对比" subTitle="爆发、常规与耐力分值" icon={<ArrowDownUp size={16} />} dimensions={filteredDimensions} segments={chartPanelSegments} accuracyFilteredOut={chartPanelAccuracyFilteredOut} durationBudget={period} windowMs={windowMs} fusionLabel={selectedFusionLabel} hasSegmentDetails={false} totalSegments={chartPanelSampleCount} selectedSegments={chartPanelSelectedCount} totalReplays={chartPanelReplayCount} totalCharts={chartPanelChartCount} coverageWarnings={filteredDimensions.filter((item) => (dimensionCoverage(item, period, windowMs) ?? 100) < 90).length} exclusions={result.exclusions} exclusionUnits={result.exclusion_units}>
            {filteredDimensions.length ? <ChartView option={columnOption(filteredDimensions, windowMs, fusion)} height={440} /> : <ChartEmpty />}
          </ChartPanel>}
          {chartMode === 'heatmap' && <ChartPanel title="类别 × 时长 × ACC 热图" subTitle={`完整结果 · 时长加权 ACC · M=${windowMs}ms`} icon={<Database size={16} />} dimensions={filteredDimensions} segments={chartPanelSegments} accuracyFilteredOut={chartPanelAccuracyFilteredOut} durationBudget={period} durationLabel="全部" allDurations windowMs={windowMs} fusionLabel="ACC 时长加权" hasSegmentDetails={false} totalSegments={chartPanelSampleCount} selectedSegments={chartPanelSelectedCount} totalReplays={chartPanelReplayCount} totalCharts={chartPanelChartCount} coverageWarnings={filteredDimensions.filter((item) => (['burst', 'regular', 'endurance'] as const).some((bucket) => (dimensionCoverage(item, bucket, windowMs) ?? 100) < 90)).length} exclusions={result.exclusions} exclusionUnits={result.exclusion_units}>
            {aggregatedChartData ? chartHeatmap.length ? <ChartView option={heatmapAggregateOption(filteredDimensions, chartHeatmap)} height={Math.max(360, Math.min(620, filteredDimensions.length * 26 + 180))} /> : <ChartEmpty /> : props.isExample ? <ChartView option={heatmapOption(filteredDimensions, heatmapSegments)} height={Math.max(360, Math.min(620, filteredDimensions.length * 26 + 180))} /> : <ChartEmpty />}
          </ChartPanel>}
          {chartMode === 'scatter' && <ChartPanel title="难度 – ACC 片段分布" subTitle="点为分箱聚合；点面积表示片段数" icon={<Activity size={16} />} dimensions={filteredDimensions} segments={chartPanelSegments} accuracyFilteredOut={chartPanelAccuracyFilteredOut} durationBudget={period} windowMs={windowMs} fusionLabel="完整片段分布" hasSegmentDetails={false} totalSegments={chartPanelSampleCount} selectedSegments={chartPanelSelectedCount} totalReplays={chartPanelReplayCount} totalCharts={chartPanelChartCount} coverageWarnings={filteredDimensions.filter((item) => (dimensionCoverage(item, period, windowMs) ?? 100) < 90).length} exclusions={result.exclusions} exclusionUnits={result.exclusion_units}>
            {aggregatedChartData ? chartScatterBins.length ? <ChartView option={scatterAggregateOption(chartScatterBins)} height={440} /> : <ChartEmpty /> : props.isExample ? filteredSegments.length ? <ChartView option={scatterOption(filteredSegments)} height={440} /> : <ChartEmpty /> : <ChartEmpty />}
          </ChartPanel>}
        </div>
        {fusion === 'compare' && (
          <div className="compare-note"><ArrowDownUp size={14} /> 并列比较仅用于雷达、排行与分组柱状；难度–ACC 图和热图按全部片段聚合，原片段可在 Best List 中逐条查看。</div>
        )}
      </section>}

      {chartMode === 'table' && (
        <section className="surface best-list-surface">
          <div className="chart-section-heading">
            <div><h2>玩家片段榜单</h2></div>
            <span className={`chart-data-indicator ${segmentPageBusy ? 'is-loading' : segmentPageError ? 'is-error' : ''}`} role="status" aria-live="polite"><span />{segmentPageBusy ? `正在读取 ${windowMs}ms · ${segmentLoadingSeconds}s` : segmentPageError ? '读取失败' : segmentTotal !== null ? `${filteredSegments.length.toLocaleString()} / ${segmentTotal.toLocaleString()} 条片段` : `已载入 ${segmentOffset + filteredSegments.length}${segmentHasMore ? '+' : ''} 条片段`}</span>
          </div>
          {segmentPageError && <InlineError>{segmentPageError}</InlineError>}
          {segmentPageError && <button className="button button-quiet button-small best-list-retry" type="button" onClick={() => setSegmentRetryToken((value) => value + 1)}>重试读取</button>}
          {segmentPageBusy && pagedSegments.length === 0 && <div className="chart-loading">正在读取片段列表…</div>}
          <SegmentExplorer
            key={`${result.analysis_id}:${scope}:${level}:${selectedParentId}:${period}:${windowMs}:${minAccuracy}`}
            segments={filteredSegments}
            search={segmentSearch}
            onSearchChange={setSegmentSearch}
            selectedSegmentId={selectedSegmentId}
            onSelectSegment={setSelectedSegmentId}
            sortKey={segmentSortKey}
            sortDirection={segmentSortDirection}
            onSortChange={changeSegmentSort}
            offset={segmentOffset}
            pageSize={segmentPageSize}
            onPageChange={setSegmentOffset}
            onReplayTarget={(id, name) => setCurrentReplayTarget({ id, name })}
            currentReplayTarget={currentReplayTarget}
            isExample={props.isExample}
            analysisId={result.analysis_id}
            dimensions={result.dimensions}
            selectedFusion={[
              resultSnapshot.selected_fusion,
              resultSnapshot.fusion_mode,
              resultSnapshot.module_selection && objectOf(resultSnapshot.module_selection).fusion,
              resultModuleSelection.fusion,
            ].find((value): value is string => typeof value === 'string')}
            totalCount={segmentTotal}
            hasMore={segmentHasMore}
            loadingMore={segmentPageBusy}
            loadError={Boolean(segmentPageError)}
          />
        </section>
      )}
      </>}
      {chartMode === 'flow' && !props.isExample && <AnalysisFlowWorkspace analysisId={result.analysis_id} embedded />}

      </div>
      <section className="surface exclusion-surface">
        <div className="exclusion-heading">
          <div className="section-icon amber"><AlertCircle size={17} /></div>
          <div><h3>过滤与排除记录</h3><p>以下项目不纳入当前能力估计。</p></div>
          <button className="text-button" onClick={() => setShowCompare((value) => !value)} type="button">
            {showCompare ? '收起详情' : '查看详情'} <ChevronDown className={showCompare ? 'rotate' : ''} size={14} />
          </button>
        </div>
        {showCompare && (
          <div className="exclusion-list">
            {Object.entries(result.exclusions).length ? Object.entries(result.exclusions).map(([reason, count]) => (
              <div key={reason}><span>{reason}</span><b>{formatCount(count)} {result.exclusion_units?.[reason] || '项'}</b></div>
            )) : <div className="no-exclusions">后端未返回排除原因统计。</div>}
          </div>
        )}
        {Object.keys(result.scan_exclusions || {}).length > 0 && (
          <details className="scan-exclusion-details result-scan-exclusions">
            <summary>扫描级排除（全目录，不限于当前玩家或本次分析）</summary>
            <div className="exclusion-list">
              {Object.entries(result.scan_exclusions || {}).map(([reason, count]) => (
                <div key={reason}><span>{reason}</span><b>{formatCount(count)} {result.scan_exclusion_units?.[reason] || '文件'}</b></div>
              ))}
            </div>
          </details>
        )}
      </section>
    </div>
  );
}

function unique(values: string[]): number | undefined {
  const valid = values.filter(Boolean);
  return valid.length ? new Set(valid).size : undefined;
}

function normalizeMissWindows(value: unknown): MissWindow[] {
  return Array.isArray(value)
    ? [...new Set(value.map(numeric).filter((window): window is MissWindow => window === 50 || window === 100 || window === 200))]
        .sort((left, right) => left - right)
    : [];
}

function storedWindowsForResult(result: AnalysisResult): MissWindow[] {
  const windows = new Set<MissWindow>();
  for (const dimension of result.dimensions) {
    for (const duration of Object.values(dimension.quality ?? {})) {
      for (const window of normalizeMissWindows(Object.keys(duration))) windows.add(window);
    }
    for (const duration of Object.values(objectOf(dimension.values))) {
      for (const window of normalizeMissWindows(Object.keys(objectOf(duration)))) windows.add(window);
    }
  }
  for (const segment of result.segments) {
    if (segment.window_ms === 50 || segment.window_ms === 100 || segment.window_ms === 200) windows.add(segment.window_ms);
  }
  return [...windows].sort((left, right) => left - right);
}
