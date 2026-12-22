import type {
  AnalysisParameters,
  AnalysisHistoryItem,
  AnalysisHistoryPage,
  AnalysisResult,
  DimensionRecord,
  DataSourceChoice,
  DimensionQualityMetrics,
  JsonRecord,
  JobPage,
  JobRecord,
  ModuleDefinition,
  ModuleCandidate,
  ModuleParameterValues,
  ModuleSelection,
  LegacyConfirmationSnapshot,
  LegacyMissWindowRule,
  PlayerChoice,
  ScanRequest,
  ScanHistoryItem,
  ScanHistoryPage,
  ScanFile,
  ScanView,
  SegmentChartData,
  SegmentSortDirection,
  SegmentSortKey,
  SegmentRecord,
  SegmentPage,
  SegmentLifecycle,
} from './types';

const API_ROOT = '/api';
let jobProgressRouteUnavailable = false;

export class ApiError extends Error {
  status?: number;

  constructor(message: string, status?: number) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

function asRecord(value: unknown): JsonRecord {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as JsonRecord)
    : {};
}

function asArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function text(value: unknown, fallback = ''): string {
  return typeof value === 'string' && value.trim() ? value : fallback;
}

function number(value: unknown): number | undefined {
  if (value === null || value === undefined || typeof value === 'boolean') return undefined;
  if (typeof value === 'string' && !value.trim()) return undefined;
  const parsed = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(parsed) ? parsed : undefined;
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_ROOT}${path}`, {
      ...init,
      headers: {
        ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
        ...init?.headers,
      },
    });
  } catch {
    throw new ApiError('无法连接本地分析服务，请确认后端已启动。');
  }

  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const detail = text(asRecord(body).detail) || text(asRecord(body).message);
    throw new ApiError(detail || `请求失败（${response.status}）`, response.status);
  }
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export async function getHealth(): Promise<boolean> {
  const body = asRecord(await request<unknown>('/health'));
  return body.ok === true || body.healthy === true || body.status === 'ok' || body.status === 'healthy';
}

export async function getSettings(): Promise<JsonRecord & {
  replay_dir: string;
  chart_dir: string;
  module_parameters: ModuleParameterValues;
}> {
  const body = asRecord(await request<unknown>('/settings'));
  const moduleParameters = Object.fromEntries(
    Object.entries(asRecord(body.module_parameters))
      .map(([moduleId, values]) => [moduleId, asRecord(values)]),
  );
  return {
    ...body,
    replay_dir: text(body.replay_dir),
    chart_dir: text(body.chart_dir),
    module_parameters: moduleParameters,
  };
}

export async function getDataSources(): Promise<DataSourceChoice[]> {
  const response = asRecord(await request<unknown>('/sources'));
  return asArray(response.sources).flatMap((item) => {
    const record = asRecord(item);
    const id = text(record.id);
    const label = text(record.label);
    const replay_dir = text(record.replay_dir);
    const chart_dir = text(record.chart_dir);
    return id && label && replay_dir && chart_dir
      ? [{ id, label, replay_dir, chart_dir }]
      : [];
  });
}

export async function putSettings(settings: JsonRecord & {
  module_parameters?: ModuleParameterValues;
  module_selection?: ModuleSelection;
}): Promise<void> {
  await request('/settings', { method: 'PUT', body: JSON.stringify(settings) });
}

function normalizeModule(item: unknown): ModuleDefinition | null {
  const record = asRecord(item);
  const id = text(record.id) || text(record.module_id) || text(record.key);
  if (!id) return null;
  return {
    id,
    name: text(record.name) || text(record.title) || id,
    stage: text(record.stage) || text(record.phase) || text(record.category) || '其他',
    version: text(record.version),
    input_type: text(record.input_type),
    output_type: text(record.output_type),
    description: text(record.description),
    language: text(record.language),
    enabled: record.enabled !== false,
    trusted: record.trusted === true,
    parameters: (record.parameters ?? record.config) as ModuleDefinition['parameters'],
  };
}

export async function getModules(): Promise<ModuleDefinition[]> {
  const response = await request<unknown>('/modules');
  const root = asRecord(response);
  const data = Array.isArray(response)
    ? response
    : asArray(root.modules ?? root.items ?? root.data);
  return data.map(normalizeModule).filter((item): item is ModuleDefinition => item !== null);
}

export async function getModuleCandidates(): Promise<ModuleCandidate[]> {
  const response = asRecord(await request<unknown>('/modules/candidates'));
  return asArray(response.modules).flatMap((item) => {
    const module = normalizeModule(item);
    const record = asRecord(item);
    if (!module) return [];
    return [{
      ...module,
      trusted: record.trusted === true,
      loadable: record.loadable === true,
      load_error: text(record.load_error) || undefined,
      requires_trust: record.requires_trust === true,
      source_sha256: typeof record.source_sha256 === 'string' ? record.source_sha256 : undefined,
      manifest_sha256: text(record.manifest_sha256),
      entrypoint: text(record.entrypoint),
    }];
  });
}

export async function trustModule(moduleId: string): Promise<void> {
  await request(`/modules/${encodeURIComponent(moduleId)}/trust`, { method: 'POST' });
}

export async function untrustModule(moduleId: string): Promise<void> {
  await request(`/modules/${encodeURIComponent(moduleId)}/trust`, { method: 'DELETE' });
}

function normalizePlayer(item: unknown): PlayerChoice | null {
  const record = asRecord(item);
  const name = text(record.name) || text(record.player_name) || text(record.username);
  const userId = record.user_id ?? record.userId ?? record.uid;
  const key = text(record.key) || text(record.player_key);
  if (!key || !name) return null;
  return {
    key,
    name,
    user_id: typeof userId === 'string' || typeof userId === 'number' ? userId : undefined,
    identity_source: text(record.identity_source) || undefined,
    replay_count: number(record.replay_count ?? record.replays),
    chart_count: number(record.chart_count ?? record.charts),
  };
}

function normalizeFile(item: unknown): ScanFile {
  const record = asRecord(item);
  const replay = text(record.replay_path) || text(record.replay);
  const chart = text(record.chart_path) || text(record.chart);
  const rawLegacyMetadata = record.legacy_metadata && typeof record.legacy_metadata === 'object'
    ? asRecord(record.legacy_metadata)
    : undefined;
  const rawConfirmation = rawLegacyMetadata ? asRecord(rawLegacyMetadata.confirmation) : {};
  const missWindowRule: LegacyMissWindowRule | undefined =
    rawConfirmation.miss_window_rule === 'pre_fix' || rawConfirmation.miss_window_rule === 'post_fix'
      ? rawConfirmation.miss_window_rule
      : undefined;
  return {
    replay_path: replay,
    replay_name: text(record.replay_name) || replay.split(/[\\/]/).pop(),
    chart_path: chart,
    chart_name: text(record.chart_name) || chart.split(/[\\/]/).pop(),
    player_name: text(record.player_name) || text(record.player),
    status: text(record.status),
    reason: text(record.reason) || text(record.exclusion_reason),
    format: text(record.format),
    legacy_metadata: rawLegacyMetadata
      ? {
        client_version: number(rawLegacyMetadata.client_version),
        file_sha256: text(rawLegacyMetadata.file_sha256),
        mode: number(rawLegacyMetadata.mode),
        mods: asArray(rawLegacyMetadata.mods).filter((value): value is string => typeof value === 'string'),
        judge_level: number(rawLegacyMetadata.judge_level),
        judgements: asRecord(rawLegacyMetadata.judgements) as Record<string, number>,
        confirmation: Object.keys(rawConfirmation).length
          ? { ...rawConfirmation, miss_window_rule: missWindowRule } as LegacyConfirmationSnapshot
          : undefined,
      }
      : undefined,
  };
}

export function normalizeScan(payload: unknown, scanId?: string): ScanView {
  const body = asRecord(payload);
  const normalizedPlayers = asArray(body.players ?? body.detected_players ?? asRecord(body.result).players)
    .map(normalizePlayer)
    .filter((item): item is PlayerChoice => item !== null);
  const players = Array.from(new Map(normalizedPlayers.map((player) => [player.key, player] as const)).values());
  const files = asArray(body.files ?? body.matches ?? body.replays ?? body.matched_files)
    .map(normalizeFile);
  return {
    scan_id: text(body.scan_id) || text(body.id) || scanId || '',
    inventory_storage_id: text(body.inventory_storage_id) || undefined,
    status: text(body.status, files.length || players.length ? 'completed' : 'scanning').toLowerCase(),
    players,
    files,
    file_count: number(body.file_count ?? body.replay_count ?? files.length),
    replay_count: number(body.replay_count ?? body.total_replays ?? body.scanned_count),
    matched_count: number(body.matched_count ?? body.matches_count ?? files.filter((file) => file.chart_path).length),
    eligible_count: number(body.eligible_count),
    rejected_count: number(body.rejected_count ?? body.excluded_count),
    rejected_replay_count: number(body.rejected_replay_count),
    rejected_chart_count: number(body.rejected_chart_count),
    exclusions: Object.fromEntries(
      Object.entries(asRecord(body.exclusions)).map(([reason, count]) => [reason, number(count) ?? 0]),
    ),
    exclusion_units: Object.fromEntries(
      Object.entries(asRecord(body.exclusion_units)).map(([reason, unit]) => [reason, text(unit, '文件')]),
    ),
    message: text(body.message) || text(body.detail),
    progress: number(body.progress),
  };
}

export async function createScan(payload: ScanRequest): Promise<ScanView> {
  const splitDirectories = (value: string) =>
    value.split(/[;\r\n]+/).map((path) => path.trim()).filter(Boolean);
  const response = await request<unknown>('/scans', {
    method: 'POST',
    body: JSON.stringify({
      ...payload,
      replay_dirs: splitDirectories(payload.replay_dir),
      chart_dirs: splitDirectories(payload.chart_dir),
    }),
  });
  return normalizeScan(response);
}

export async function getScan(scanId: string): Promise<ScanView> {
  return normalizeScan(await request<unknown>(`/scans/${encodeURIComponent(scanId)}`), scanId);
}

export async function getScanFiles(
  scanId: string,
  options: { offset?: number; limit?: number; query?: string; legacyOnly?: boolean } = {},
): Promise<{ items: ScanFile[]; total: number; offset: number; limit: number }> {
  const query = new URLSearchParams({
    offset: String(options.offset ?? 0),
    limit: String(options.limit ?? 200),
    q: options.query ?? '',
    legacy_only: String(options.legacyOnly === true),
  });
  const body = asRecord(await request<unknown>(
    `/scans/${encodeURIComponent(scanId)}/files?${query.toString()}`,
  ));
  const items = asArray(body.items).map(normalizeFile);
  return {
    items,
    total: number(body.total) ?? items.length,
    offset: number(body.offset) ?? options.offset ?? 0,
    limit: number(body.limit) ?? options.limit ?? 200,
  };
}

export async function getScanHistory(limit = 20, offset = 0): Promise<ScanHistoryPage> {
  const body = asRecord(await request<unknown>(`/scans?limit=${limit}&offset=${offset}`));
  const items = asArray(body.items).flatMap((item): ScanHistoryItem[] => {
    const record = asRecord(item);
    const scanId = text(record.scan_id);
    if (!scanId) return [];
    return [{
      scan_id: scanId,
      status: text(record.status).toLowerCase(),
      progress: number(record.progress) ?? 0,
      message: text(record.message),
      created_at: text(record.created_at),
      replay_count: number(record.replay_count) ?? 0,
      matched_count: number(record.matched_count) ?? 0,
      eligible_count: number(record.eligible_count) ?? 0,
      rejected_count: number(record.rejected_count) ?? 0,
      cancelable: record.cancelable === true,
    }];
  });
  return {
    items,
    total: number(body.total) ?? items.length,
    limit: number(body.limit) ?? limit,
    offset: number(body.offset) ?? offset,
  };
}

export async function cancelScan(scanId: string): Promise<void> {
  await request<unknown>(`/scans/${encodeURIComponent(scanId)}/cancel`, { method: 'POST' });
}

export async function getJobs(limit = 50, offset = 0, signal?: AbortSignal): Promise<JobPage> {
  const body = asRecord(await request<unknown>(`/jobs?limit=${limit}&offset=${offset}`, { signal }));
  const items = asArray(body.items).flatMap((item): JobRecord[] => {
    const record = asRecord(item);
    const id = text(record.id);
    if (!id) return [];
    return [{
      id,
      task_type: text(record.task_type, 'analysis'),
      status: text(record.status).toLowerCase(),
      progress: number(record.progress) ?? 0,
      message: text(record.message),
      error: text(record.error) || undefined,
      created_at: text(record.created_at),
      updated_at: text(record.updated_at),
      scan_id: text(record.scan_id) || undefined,
      player_name: text(record.player_name) || undefined,
      player_key: text(record.player_key) || undefined,
      analysis_id: text(record.analysis_id) || null,
      replay_count: number(record.replay_count),
      chart_count: number(record.chart_count),
      matched_count: number(record.matched_count),
      eligible_count: number(record.eligible_count),
      rejected_count: number(record.rejected_count),
      cancelable: record.cancelable === true,
      cancel_reason: text(record.cancel_reason) || null,
      deletable: record.deletable === true,
      configuration: asRecord(record.configuration),
      workflow: asRecord(record.workflow),
    }];
  });
  return {
    items,
    total: number(body.total) ?? items.length,
    limit: number(body.limit) ?? limit,
    offset: number(body.offset) ?? offset,
  };
}

export async function cancelJob(jobId: string): Promise<JsonRecord> {
  return asRecord(await request<unknown>(`/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }));
}

export async function deleteJob(jobId: string): Promise<void> {
  await request(`/jobs/${encodeURIComponent(jobId)}`, { method: 'DELETE' });
}

export async function deleteScan(scanId: string): Promise<void> {
  await request(`/scans/${encodeURIComponent(scanId)}`, { method: 'DELETE' });
}

export async function deleteAnalysis(analysisId: string): Promise<void> {
  await request(`/analyses/${encodeURIComponent(analysisId)}`, { method: 'DELETE' });
}

function normalizeDimension(item: unknown, index: number): DimensionRecord | null {
  const record = asRecord(item);
  const label = text(record.label) || text(record.name) || text(record.title);
  if (!label) return null;
  const scope = text(record.scope) || text(record.mode) || text(record.kind) || 'RC';
  return {
    ...record,
    id: text(record.id) || text(record.key) || `${scope}-${index}`,
    label,
    level: text(record.level) || text(record.dimension_level) || (record.parent_id ? 'sub' : 'major'),
    scope,
    parent_id: text(record.parent_id) || text(record.parent_key),
    score: number(record.score ?? record.value ?? record.ability),
    values: asRecord(record.values ?? record.scores),
    coverage: (record.coverage ?? record.coverage_ratio) as DimensionRecord['coverage'],
    target_seconds: number(record.target_seconds ?? record.target),
    effective_seconds: number(record.effective_seconds ?? record.selected_seconds),
    segment_count: number(record.segment_count ?? record.valid_segments),
    replay_count: number(record.replay_count),
    chart_count: number(record.chart_count),
    quality: normalizeDimensionQuality(record.quality),
  };
}

function normalizeDimensionQuality(value: unknown): DimensionRecord['quality'] {
  const quality: NonNullable<DimensionRecord['quality']> = {};
  for (const [duration, rawWindows] of Object.entries(asRecord(value))) {
    const windows: Record<string, DimensionQualityMetrics> = {};
    for (const [window, rawMetric] of Object.entries(asRecord(rawWindows))) {
      const metric = asRecord(rawMetric);
      const normalized: DimensionQualityMetrics = { ...metric };
      for (const key of [
        'coverage',
        'effective_seconds',
        'target_seconds',
        'selected_segments',
        'selected_replay_count',
        'selected_chart_count',
        'rejected_low_accuracy',
        'rejected_unavailable_accuracy',
      ] as const) {
        const parsed = number(metric[key]);
        if (parsed === undefined) delete normalized[key];
        else normalized[key] = parsed;
      }
      if (Array.isArray(metric.selected_replay_ids)) {
        normalized.selected_replay_ids = metric.selected_replay_ids.filter(
          (id): id is string => typeof id === 'string',
        );
      }
      if (Array.isArray(metric.selected_chart_hashes)) {
        normalized.selected_chart_hashes = metric.selected_chart_hashes.filter(
          (hash): hash is string => typeof hash === 'string',
        );
      }
      if (typeof metric.insufficient_data === 'boolean') {
        normalized.insufficient_data = metric.insufficient_data;
      } else {
        delete normalized.insufficient_data;
      }
      windows[window] = normalized;
    }
    quality[duration] = windows;
  }
  return quality;
}

function fuseAnchoredScore(difficulty: number, accuracyPercent: number): number {
  return difficulty + Math.abs(difficulty) * ((accuracyPercent / 100) / 0.95 - 1);
}

export function normalizeSegment(item: unknown, index: number): SegmentRecord | null {
  const record = asRecord(item);
  const category = text(record.category) || text(record.label) || text(record.dimension);
  const difficulty = number(record.difficulty ?? record.rc ?? record.ln);
  const rawAccuracy = number(record.accuracy ?? record.acc);
  if (!category || difficulty === undefined || rawAccuracy === undefined) return null;
  const accuracy = rawAccuracy <= 1 ? rawAccuracy * 100 : rawAccuracy;
  const rawWindow = record.window_ms ?? record.miss_window;
  const parsedWindow = number(rawWindow) ?? Number(String(rawWindow ?? '').match(/\d+/)?.[0]);
  const fusion = text(record.fusion) || text(record.fusion_mode) || undefined;
  return {
    id: text(record.id) || `${category}-${index}`,
    dimension_id: text(record.dimension_id),
    parent_id: text(record.parent_id) || null,
    dimension_level: text(record.dimension_level),
    category,
    scope: text(record.scope) || text(record.mode) || 'RC',
    duration_seconds: number(record.duration_seconds ?? record.duration) ?? 0,
    start_ms: number(record.start_ms),
    end_ms: number(record.end_ms),
    difficulty,
    accuracy,
    score: number(record.score ?? record.fused_score) ?? fuseAnchoredScore(difficulty, accuracy),
    window_ms: parsedWindow === 50 || parsedWindow === 200 ? parsedWindow : 100,
    fusion,
    replay_name: text(record.replay_name) || text(record.replay),
    chart_name: text(record.chart_name) || text(record.chart),
    source: text(record.source) || undefined,
    identity_source: text(record.identity_source) || undefined,
    duration_class: text(record.duration_class),
    selected_for_budgets: asArray(record.selected_for_budgets).filter((bucket): bucket is string => typeof bucket === 'string'),
    valid: record.valid !== false,
    filter_reason: text(record.filter_reason) || undefined,
    replay_id: text(record.replay_id),
    chart_hash: text(record.chart_hash),
  };
}

export function normalizeAnalysis(payload: unknown): AnalysisResult {
  const body = asRecord(payload);
  const data = asRecord(body.result ?? body.data ?? body);
  const analysisId = text(data.analysis_id) || text(data.id);
  const dimensions = asArray(data.dimensions ?? data.metrics ?? data.axes)
    .map(normalizeDimension)
    .filter((item): item is DimensionRecord => item !== null);
  const segments = asArray(data.segments ?? data.fragments ?? data.samples)
    .slice(0, analysisId ? 0 : 160)
      .map(normalizeSegment)
      .filter((item): item is SegmentRecord => item !== null);
  const summary = asRecord(data.summary ?? data.quality ?? data.statistics);
  const exclusions = asRecord(data.exclusions ?? data.filtered_reasons ?? data.filter_reasons);
  const exclusionUnits = asRecord(data.exclusion_units);
  const scanExclusions = asRecord(data.scan_exclusions);
  const scanExclusionUnits = asRecord(data.scan_exclusion_units);

  return {
    analysis_id: analysisId,
    player_name: text(data.player_name) || text(asRecord(data.player).name),
    created_at: text(data.created_at),
    dimensions,
    segments,
    exclusions: Object.fromEntries(
      Object.entries(exclusions).map(([key, value]) => [key, number(value) ?? 0]),
    ),
    exclusion_units: Object.fromEntries(
      Object.entries(exclusionUnits).map(([key, value]) => [key, text(value, '项')]),
    ),
    scan_exclusions: Object.fromEntries(
      Object.entries(scanExclusions).map(([key, value]) => [key, number(value) ?? 0]),
    ),
    scan_exclusion_units: Object.fromEntries(
      Object.entries(scanExclusionUnits).map(([key, value]) => [key, text(value, '文件')]),
    ),
    summary: {
      coverage: number(summary.coverage ?? summary.coverage_ratio),
      effective_seconds: number(summary.effective_seconds ?? summary.selected_seconds),
      target_seconds: number(summary.target_seconds ?? summary.target),
      segment_count: number(summary.segment_count ?? summary.valid_segments),
      replay_count: number(summary.replay_count ?? summary.replays),
      chart_count: number(summary.chart_count ?? summary.unique_charts),
      manually_attributed_legacy_replay_count: number(summary.manually_attributed_legacy_replay_count),
    },
    configuration: asRecord(data.configuration ?? data.config),
    configuration_snapshot: asRecord(data.configuration_snapshot),
  };
}

export async function createAnalysis(payload: {
  scan_id: string;
  player_keys: string[];
  parameters: AnalysisParameters;
  module_selection: ModuleSelection;
  module_parameters?: ModuleParameterValues;
  compare_fusion: boolean;
}): Promise<JsonRecord> {
  return asRecord(await request<unknown>('/analyses', {
    method: 'POST',
    body: JSON.stringify(payload),
  }));
}

export async function resumeAnalysisJob(jobId: string): Promise<JsonRecord> {
  return asRecord(await request<unknown>(`/jobs/${encodeURIComponent(jobId)}/resume`, {
    method: 'POST',
  }));
}

export async function getJob(jobId: string, signal?: AbortSignal): Promise<JsonRecord> {
  return asRecord(await request<unknown>(`/jobs/${encodeURIComponent(jobId)}`, { signal }));
}

export async function getJobProgress(jobId: string, signal?: AbortSignal): Promise<JsonRecord> {
  if (jobProgressRouteUnavailable) return getJob(jobId, signal);
  try {
    return asRecord(await request<unknown>(`/jobs/${encodeURIComponent(jobId)}/progress`, { signal }));
  } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 404) throw error;
    const legacyJob = await getJob(jobId, signal);
    jobProgressRouteUnavailable = true;
    return legacyJob;
  }
}

export async function getAnalysis(analysisId: string): Promise<AnalysisResult> {
  return normalizeAnalysis(await request<unknown>(`/analyses/${encodeURIComponent(analysisId)}`));
}

export async function getAnalysisSegments(
  analysisId: string,
  filters: {
    offset?: number;
    limit?: number;
    query?: string;
    scope?: string;
    level?: string;
    dimensionId?: string;
    durationClass?: string;
    windowMs?: number;
    minAccuracy?: number;
    sortBy?: SegmentSortKey;
    sortDirection?: SegmentSortDirection;
    signal?: AbortSignal;
  } = {},
): Promise<SegmentPage> {
  const query = new URLSearchParams();
  query.set('offset', String(filters.offset ?? 0));
  query.set('limit', String(filters.limit ?? 200));
  if (filters.query) query.set('q', filters.query);
  if (filters.scope && filters.scope !== '全部') query.set('scope', filters.scope);
  if (filters.level && filters.level !== '全部层级') query.set('level', filters.level);
  if (filters.dimensionId) query.set('dimension_id', filters.dimensionId);
  if (filters.durationClass) query.set('duration_class', filters.durationClass);
  if (filters.windowMs) query.set('window_ms', String(filters.windowMs));
  query.set('min_accuracy', String(filters.minAccuracy ?? 90));
  query.set('sort_by', filters.sortBy ?? 'score');
  query.set('sort_direction', filters.sortDirection ?? 'desc');
  const body = asRecord(await request<unknown>(
    `/analyses/${encodeURIComponent(analysisId)}/segments?${query.toString()}`,
    { signal: filters.signal },
  ));
  const offset = number(body.offset) ?? 0;
  const limit = number(body.limit) ?? 200;
  const total = body.total === null || body.total === undefined ? null : number(body.total) ?? null;
  return {
    items: asArray(body.items).map(normalizeSegment).filter((item): item is SegmentRecord => item !== null),
    total,
    has_more: typeof body.has_more === 'boolean' ? body.has_more : total !== null && offset + limit < total,
    offset,
    limit,
  };
}

export async function getAnalysisSegmentChartData(
  analysisId: string,
  filters: {
    scope?: string;
    level?: string;
    dimensionId?: string;
    windowMs?: number;
    minAccuracy?: number;
    signal?: AbortSignal;
  } = {},
): Promise<SegmentChartData> {
  const query = new URLSearchParams();
  if (filters.scope && filters.scope !== '全部') query.set('scope', filters.scope);
  if (filters.level && filters.level !== '全部层级') query.set('level', filters.level);
  if (filters.dimensionId) query.set('dimension_id', filters.dimensionId);
  if (filters.windowMs) query.set('window_ms', String(filters.windowMs));
  query.set('min_accuracy', String(filters.minAccuracy ?? 90));
  const queryString = query.toString();
  const suffix = queryString ? `?${queryString}` : '';
  const body = asRecord(await request<unknown>(
    `/analyses/${encodeURIComponent(analysisId)}/segment-chart-data${suffix}`,
    { signal: filters.signal },
  ));
  const statsByDuration = asArray(body.stats_by_duration).flatMap((raw) => {
    const item = asRecord(raw);
    const durationClass = text(item.duration_class);
    if (!durationClass) return [];
    return [{
      duration_class: durationClass,
      candidate_count: number(item.candidate_count) ?? number(item.sample_count) ?? 0,
      sample_count: number(item.sample_count) ?? 0,
      selected_count: number(item.selected_count) ?? 0,
      replay_count: number(item.replay_count) ?? 0,
      chart_count: number(item.chart_count) ?? 0,
    }];
  });
  const heatmap = asArray(body.heatmap).flatMap((raw) => {
    const item = asRecord(raw);
    const dimensionId = text(item.dimension_id);
    const durationClass = text(item.duration_class);
    if (!dimensionId || !durationClass) return [];
    return [{
      dimension_id: dimensionId,
      duration_class: durationClass,
      weighted_accuracy: number(item.weighted_accuracy) ?? 0,
      duration_seconds: number(item.duration_seconds) ?? 0,
      sample_count: number(item.sample_count) ?? 0,
    }];
  });
  const scatterBins = asArray(body.scatter_bins).flatMap((raw) => {
    const item = asRecord(raw);
    const scope = text(item.scope);
    const difficultyCenter = number(item.difficulty_center);
    const accuracyCenter = number(item.accuracy_center);
    if (!scope || difficultyCenter === undefined || accuracyCenter === undefined) return [];
    return [{
      scope,
      duration_class: text(item.duration_class),
      difficulty_center: difficultyCenter,
      accuracy_center: accuracyCenter,
      sample_count: number(item.sample_count) ?? 0,
      duration_seconds: number(item.duration_seconds) ?? 0,
    }];
  });
  return {
    analysis_id: text(body.analysis_id) || analysisId,
    total_count: number(body.total_count) ?? 0,
    candidate_count: number(body.candidate_count) ?? number(body.total_count) ?? 0,
    replay_count: number(body.replay_count) ?? 0,
    chart_count: number(body.chart_count) ?? 0,
    selected_count: number(body.selected_count) ?? 0,
    stats_by_duration: statsByDuration,
    heatmap,
    scatter_bins: scatterBins,
  };
}

export async function getSegmentLifecycle(
  analysisId: string, segmentId: string, view?: { start: number; end: number }, signal?: AbortSignal,
): Promise<SegmentLifecycle> {
  const query = view ? `?view_start_ms=${view.start}&view_end_ms=${view.end}` : '';
  const body = asRecord(await request<unknown>(
    `/analyses/${encodeURIComponent(analysisId)}/segments/${encodeURIComponent(segmentId)}/lifecycle${query}`,
    { signal },
  ));
  const blacklist = asRecord(body.blacklist);
  return {
    analysis_id: text(body.analysis_id),
    segment_id: text(body.segment_id),
    replay_sha256: text(body.replay_sha256) || null,
    chart_hash: text(body.chart_hash) || null,
    chart_blacklist: body.chart_blacklist ? asRecord(body.chart_blacklist) : null,
    preview: asRecord(body.preview),
    blacklist: {
      blocked: blacklist.blocked === true,
      reason: text(blacklist.reason) || null,
      affects_existing_analysis: blacklist.affects_existing_analysis === true,
    },
    nodes: asArray(body.nodes).flatMap((raw): SegmentLifecycle['nodes'] => {
      const node = asRecord(raw);
      const stage = text(node.stage);
      if (!stage) return [];
      const data = node.data;
      return [{
        stage,
        available: node.available === true,
        data: data && typeof data === 'object' && !Array.isArray(data) ? asRecord(data) : null,
        missing_reason: text(node.missing_reason) || null,
      }];
    }),
    unavailable_stages: asArray(body.unavailable_stages).filter((stage): stage is string => typeof stage === 'string'),
  };
}

export async function addReplayBlacklist(replaySha256: string, reason: string, name = ''): Promise<void> {
  await request('/replay-blacklist', {
    method: 'PUT',
    body: JSON.stringify({ replay_sha256: replaySha256, reason, name }),
  });
}

export async function removeReplayBlacklist(replaySha256: string): Promise<void> {
  await request(`/replay-blacklist/${encodeURIComponent(replaySha256)}`, { method: 'DELETE' });
}

export async function getAnalysisHistory(limit = 20, offset = 0): Promise<AnalysisHistoryPage> {
  const body = asRecord(await request<unknown>(`/analyses?limit=${limit}&offset=${offset}`));
  const items = asArray(body.items).flatMap((item): AnalysisHistoryItem[] => {
    const record = asRecord(item);
    const id = text(record.analysis_id);
    if (!id) return [];
    const summary = asRecord(record.summary);
    return [{
      analysis_id: id,
      player_name: text(record.player_name) || '未知玩家',
      created_at: text(record.created_at),
      summary: {
        coverage: number(summary.coverage),
        effective_seconds: number(summary.effective_seconds),
        target_seconds: number(summary.target_seconds),
        segment_count: number(summary.segment_count),
        replay_count: number(summary.replay_count),
        chart_count: number(summary.chart_count),
      },
      configuration_snapshot: asRecord(record.configuration_snapshot),
    }];
  });
  return {
    items,
    total: number(body.total) ?? items.length,
    limit: number(body.limit) ?? limit,
    offset: number(body.offset) ?? offset,
  };
}

export function getStatus(record: JsonRecord): string {
  return (text(record.status) || text(record.state)).toLowerCase();
}

export function getProgress(record: JsonRecord): number | undefined {
  const value = number(record.progress ?? record.progress_percent);
  if (value === undefined) return undefined;
  return Math.max(0, Math.min(100, value <= 1 ? value * 100 : value));
}

export function getJobAnalysisId(record: JsonRecord): string {
  return text(record.analysis_id) || text(asRecord(record.result).analysis_id);
}

export function getJobMessage(record: JsonRecord): string {
  return text(record.message) || text(record.current_stage) || text(record.detail);
}
