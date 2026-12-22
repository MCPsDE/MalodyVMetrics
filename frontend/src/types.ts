export type JsonRecord = Record<string, unknown>;

export type ModuleParameterDefinition = {
  type?: string;
  default?: unknown;
  values?: unknown[];
  min?: number;
  max?: number;
  max_length?: number;
  [key: string]: unknown;
};

export type ModuleParameterSchema = Record<string, ModuleParameterDefinition | string | number | boolean | null>;
export type ModuleParameterValues = Record<string, JsonRecord>;

export type ModuleDefinition = {
  id: string;
  name: string;
  stage: string;
  version?: string;
  input_type?: string;
  output_type?: string;
  description?: string;
  language?: string;
  enabled?: boolean;
  trusted?: boolean;
  parameters?: ModuleParameterSchema | Array<{ name: string; value?: unknown; type?: string }>;
};

export type ModuleCandidate = ModuleDefinition & {
  trusted: boolean;
  loadable: boolean;
  load_error?: string | null;
  requires_trust?: boolean;
  source_sha256?: string | null;
  manifest_sha256?: string;
  entrypoint?: string;
};

export type PlayerChoice = {
  key: string;
  name: string;
  user_id?: string | number;
  identity_source?: 'replay' | 'manual' | string;
  replay_count?: number;
  chart_count?: number;
};

export type DataSourceChoice = {
  id: string;
  label: string;
  replay_dir: string;
  chart_dir: string;
};

export type ScanFile = {
  replay_path?: string;
  replay_name?: string;
  chart_path?: string;
  chart_name?: string;
  player_name?: string;
  status?: string;
  reason?: string;
  format?: string;
  legacy_metadata?: {
    client_version?: number;
    file_sha256?: string;
    mode?: number;
    mods?: string[];
    judge_level?: number;
    judgements?: Record<string, number>;
    confirmation?: LegacyConfirmationSnapshot;
  };
};

export type LegacyMissWindowRule = 'pre_fix' | 'post_fix';

export type LegacyConfirmationSnapshot = {
  miss_window_rule?: LegacyMissWindowRule;
  [key: string]: unknown;
};

export type LegacyConfirmationForm = {
  file_sha256: string;
  player_name: string;
  user_id: string;
  keycodes: [string, string, string, string];
  identity_confirmed: boolean;
  judge_level_c_confirmed: boolean;
  pro_judge: false;
  no_custom_judge_confirmed: boolean;
  mods_confirmed: boolean;
  miss_window_rule: LegacyMissWindowRule | '';
};

export type ScanView = {
  scan_id: string;
  status: string;
  players: PlayerChoice[];
  files: ScanFile[];
  inventory_storage_id?: string;
  file_count?: number;
  replay_count?: number;
  matched_count?: number;
  eligible_count?: number;
  rejected_count?: number;
  rejected_replay_count?: number;
  rejected_chart_count?: number;
  exclusions?: Record<string, number>;
  exclusion_units?: Record<string, string>;
  message?: string;
  progress?: number;
};

export type ScanHistoryItem = {
  scan_id: string;
  status: string;
  progress: number;
  message: string;
  created_at: string;
  replay_count: number;
  matched_count: number;
  eligible_count: number;
  rejected_count: number;
  cancelable: boolean;
};

export type ScanHistoryPage = {
  items: ScanHistoryItem[];
  total: number;
  limit: number;
  offset: number;
};

export type JobRecord = {
  id: string;
  task_type: 'scan' | 'analysis' | string;
  workflow?: JsonRecord;
  status: string;
  progress: number;
  message: string;
  error?: string;
  created_at: string;
  updated_at: string;
  scan_id?: string;
  player_name?: string;
  player_key?: string;
  analysis_id?: string | null;
  replay_count?: number;
  chart_count?: number;
  matched_count?: number;
  eligible_count?: number;
  rejected_count?: number;
  cancelable: boolean;
  cancel_reason?: string | null;
  deletable: boolean;
  configuration?: JsonRecord;
};

export type JobPage = {
  items: JobRecord[];
  total: number;
  total_active?: number;
  limit: number;
  offset: number;
};

export type SegmentRecord = {
  id: string;
  dimension_id?: string;
  parent_id?: string | null;
  dimension_level?: string;
  category: string;
  scope: 'RC' | 'LN' | string;
  duration_seconds: number;
  start_ms?: number;
  end_ms?: number;
  difficulty: number;
  accuracy: number;
  score: number;
  window_ms: number;
  fusion?: string;
  replay_name: string;
  chart_name: string;
  source?: 'malody' | 'osu' | string;
  identity_source?: 'replay' | 'manual' | string;
  duration_class?: string;
  selected_for_budgets?: string[];
  valid?: boolean;
  filter_reason?: string;
  replay_id?: string;
  chart_hash?: string;
};

export type SegmentPage = {
  items: SegmentRecord[];
  total: number | null;
  has_more: boolean;
  offset: number;
  limit: number;
};

export type SegmentSortKey = 'score' | 'difficulty' | 'accuracy' | 'duration_seconds' | 'category' | 'scope' | 'window_ms';

export type SegmentSortDirection = 'asc' | 'desc';

export type SegmentDurationStats = {
  duration_class: 'burst' | 'regular' | 'endurance' | string;
  candidate_count: number;
  sample_count: number;
  selected_count: number;
  replay_count: number;
  chart_count: number;
};

export type SegmentHeatmapCell = {
  dimension_id: string;
  duration_class: 'burst' | 'regular' | 'endurance' | string;
  weighted_accuracy: number;
  duration_seconds: number;
  sample_count: number;
};

export type SegmentScatterBin = {
  scope: 'RC' | 'LN' | string;
  duration_class: 'burst' | 'regular' | 'endurance' | string;
  difficulty_center: number;
  accuracy_center: number;
  sample_count: number;
  duration_seconds: number;
};

export type SegmentChartData = {
  analysis_id: string;
  total_count: number;
  candidate_count: number;
  replay_count: number;
  chart_count: number;
  selected_count: number;
  stats_by_duration: SegmentDurationStats[];
  heatmap: SegmentHeatmapCell[];
  scatter_bins: SegmentScatterBin[];
};

export type SegmentLifecycleNode = {
  stage: string;
  available: boolean;
  data?: JsonRecord | null;
  missing_reason?: string | null;
};

export type SegmentLifecycle = {
  analysis_id: string;
  segment_id: string;
  replay_sha256?: string | null;
  chart_hash?: string | null;
  chart_blacklist?: JsonRecord | null;
  preview?: JsonRecord;
  blacklist: {
    blocked: boolean;
    reason?: string | null;
    affects_existing_analysis: boolean;
  };
  nodes: SegmentLifecycleNode[];
  unavailable_stages: string[];
};

export type DimensionRecord = {
  id: string;
  label: string;
  level: 'total' | 'major' | 'sub' | string;
  scope: 'RC' | 'LN' | string;
  parent_id?: string;
  score?: number;
  values?: JsonRecord;
  coverage?: number | JsonRecord;
  target_seconds?: number;
  effective_seconds?: number;
  segment_count?: number;
  replay_count?: number;
  chart_count?: number;
  quality?: Record<string, Record<string, DimensionQualityMetrics>>;
  [key: string]: unknown;
};

export type DimensionQualityMetrics = JsonRecord & {
  coverage?: number;
  effective_seconds?: number;
  target_seconds?: number;
  selected_segments?: number;
  selected_replay_count?: number;
  selected_chart_count?: number;
  selected_replay_ids?: string[];
  selected_chart_hashes?: string[];
  rejected_low_accuracy?: number;
  rejected_unavailable_accuracy?: number;
  insufficient_data?: boolean;
};

export type AnalysisResult = {
  analysis_id: string;
  player_name?: string;
  created_at?: string;
  dimensions: DimensionRecord[];
  segments: SegmentRecord[];
  exclusions: Record<string, number>;
  exclusion_units?: Record<string, string>;
  scan_exclusions?: Record<string, number>;
  scan_exclusion_units?: Record<string, string>;
  summary: {
    coverage?: number;
    effective_seconds?: number;
    target_seconds?: number;
    segment_count?: number;
    replay_count?: number;
    chart_count?: number;
    manually_attributed_legacy_replay_count?: number;
  };
  configuration?: JsonRecord;
  configuration_snapshot?: JsonRecord;
};

export type AnalysisHistoryItem = {
  analysis_id: string;
  player_name: string;
  created_at: string;
  summary: AnalysisResult['summary'];
  configuration_snapshot: JsonRecord;
};

export type AnalysisHistoryPage = {
  items: AnalysisHistoryItem[];
  total: number;
  limit: number;
  offset: number;
};

export type AnalysisParameters = {
  min_accuracy: number;
  break_gap_seconds: number;
  min_segment_seconds: number;
  difficulty_od: number | null;
  burst_max_seconds: number;
  regular_max_seconds: number;
  miss_windows_ms: Array<50 | 100 | 200>;
  weight_by: 'duration' | 'notes';
  joined_od_weight_by: 'duration' | 'notes';
  budgets: {
    sub: { burst: number; regular: number; endurance: number };
    parent: { burst: number; regular: number; endurance: number };
  };
};

export type ModuleSelection = Record<string, string>;

export type ScanRequest = {
  replay_dir: string;
  chart_dir: string;
  module_selection: ModuleSelection;
  module_parameters: ModuleParameterValues;
  legacy_confirmations?: Array<Record<string, unknown>>;
};
