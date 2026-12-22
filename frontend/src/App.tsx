import { useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react';
import {
  Activity,
  AlertCircle,
  ArrowRight,
  Blocks,
  Check,
  ChevronLeft,
  ChevronRight,
  Clock3,
  Database,
  FileClock,
  FileCheck2,
  FolderOpen,
  HardDrive,
  Info,
  LayoutDashboard,
  LoaderCircle,
  Play,
  RefreshCw,
  ScanSearch,
  Search,
  Trash2,
  Settings2,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Target,
  X,
} from 'lucide-react';
import {
  ApiError,
  cancelScan,
  createAnalysis,
  createScan,
  getDataSources,
  getAnalysis,
  getAnalysisHistory,
  getJobs,
  getScanHistory,
  getHealth,
  getJob,
  getJobProgress,
  getJobAnalysisId,
  getJobMessage,
  cancelJob,
  deleteAnalysis,
  deleteJob,
  deleteScan,
  resumeAnalysisJob,
  getModuleCandidates,
  getModules,
  getProgress,
  getScan,
  getScanFiles,
  getSettings,
  getStatus,
  normalizeAnalysis,
  putSettings,
  trustModule,
  untrustModule,
} from './api';
import {
  DEFAULT_PARAMETERS,
  DEFAULT_SETTINGS,
  SAMPLE_DIMENSIONS,
  SAMPLE_EXCLUSIONS,
  SAMPLE_MODULES,
  SAMPLE_SEGMENTS,
  STAGE_LABELS,
} from './data';
import type {
  AnalysisParameters,
  AnalysisHistoryPage,
  AnalysisResult,
  DataSourceChoice,
  JsonRecord,
  ModuleDefinition,
  ModuleCandidate,
  ModuleParameterDefinition,
  ModuleParameterValues,
  ModuleSelection,
  LegacyConfirmationForm,
  ScanHistoryPage,
  JobPage,
  JobRecord,
  ScanFile,
  ScanView,
} from './types';
import PlayerIdentityPicker, { type PlayerIdentitySelection } from './PlayerIdentityPicker';
import ScanFileList from './ScanFileList';
import ExclusionManager, { ExclusionPolicyToggle } from './exclusions/ExclusionManager';
import AppearanceToggle from './AppearanceToggle';
import { DURATION_NAMES, formatCount } from './resultViewUtils';
import { AnalysisHistoryWorkspace } from './workspace/AnalysisHistoryWorkspace';
import { JobDetailsDialog } from './workspace/JobDetailsDialog';
import { OverviewTaskPanel } from './workspace/OverviewTaskPanel';
import { ResultExplorer } from './workspace/ResultExplorer';
import { TaskCenter } from './workspace/TaskCenter';
import { ChoiceButton, ControlGroup, InlineError } from './workspace/WorkspacePrimitives';
import {
  ACCURACY_WINDOW_NAMES,
  formatProgress,
  formatScanCreatedAt,
  isFailure,
  isSuccess,
  isTerminal,
  numeric,
  objectOf,
  textOf,
} from './workspace/workspaceViewUtils';

type Page = 'overview' | 'scan' | 'modules' | 'history' | 'tasks' | 'exclusions';
type AppSettings = typeof DEFAULT_SETTINGS;
const ACTIVE_SCAN_STORAGE_KEY = 'malodyv-metrics-active-scan';
const ACTIVE_ANALYSIS_STORAGE_KEY = 'malodyv-metrics-active-analysis';

function readActiveScanId(): string | null {
  try {
    return window.sessionStorage.getItem(ACTIVE_SCAN_STORAGE_KEY);
  } catch {
    return null;
  }
}

function saveActiveScanId(scanId: string | null): void {
  try {
    if (scanId) window.sessionStorage.setItem(ACTIVE_SCAN_STORAGE_KEY, scanId);
    else window.sessionStorage.removeItem(ACTIVE_SCAN_STORAGE_KEY);
  } catch {
    return;
  }
}

function readActiveAnalysisJobId(): string | null {
  try {
    return window.localStorage.getItem(ACTIVE_ANALYSIS_STORAGE_KEY);
  } catch {
    return null;
  }
}

function saveActiveAnalysisJobId(jobId: string | null): void {
  try {
    if (jobId) window.localStorage.setItem(ACTIVE_ANALYSIS_STORAGE_KEY, jobId);
    else window.localStorage.removeItem(ACTIVE_ANALYSIS_STORAGE_KEY);
  } catch {
    return;
  }
}

function isRetryableScanError(error: unknown): boolean {
  return error instanceof ApiError && (error.status === undefined || error.status >= 500);
}

async function getScanUntilAvailable(
  scanId: string,
  shouldContinue: () => boolean,
): Promise<ScanView | null> {
  while (shouldContinue()) {
    try {
      return await getScan(scanId);
    } catch (error) {
      if (!isRetryableScanError(error)) {
        saveActiveScanId(null);
        throw error;
      }
      await pause(2000);
    }
  }
  return null;
}

async function pollScanUntilTerminal(
  scanId: string,
  initial: ScanView,
  onUpdate: (scan: ScanView) => void,
  shouldContinue: () => boolean = () => true,
): Promise<ScanView | null> {
  let current = initial;
  while (shouldContinue()) {
    onUpdate(current);
    if (isTerminal(current.status)) {
      saveActiveScanId(null);
      return current;
    }
    await pause(1000);
    if (!shouldContinue()) return null;
    const latest = await getScanUntilAvailable(scanId, shouldContinue);
    if (!latest) return null;
    current = latest;
  }
  return null;
}

const CONFIGURABLE_MODULE_STAGES = new Set([
  'replay_parser',
  'chart_parser',
  'alignment',
  'segmenter',
  'selector',
  'classifier',
  'difficulty',
  'rc_accuracy',
  'ln_accuracy',
]);
const MODULE_STAGE_ORDER = [
  'replay_parser',
  'chart_parser',
  'alignment',
  'segmenter',
  'selector',
  'classifier',
  'difficulty',
  'rc_accuracy',
  'ln_accuracy',
];
const BUILTIN_STAGE_MODULES: ModuleDefinition[] = [
  {
    id: 'auto-replay-parser',
    name: '自动回放解析器',
    stage: 'replay_parser',
    version: '1.0.0',
    description: '按 .mrv、.mr、.osr 格式自动分派解析器。',
    language: 'Python',
    enabled: true,
    trusted: true,
  },
  {
    id: 'malody-mrv',
    name: 'MalodyV Replay Parser',
    stage: 'replay_parser',
    version: '1.0.0',
    description: '解析新版 .mrv 回放并验证逐 note 对齐。',
    language: 'Python',
    enabled: true,
    trusted: true,
  },
  {
    id: 'legacy-mr',
    name: 'Legacy .mr Parser',
    stage: 'replay_parser',
    version: '1.0.0',
    description: '解析旧版 .mr；玩家归属与判定条件须确认。',
    language: 'Python',
    enabled: true,
    trusted: true,
  },
  {
    id: 'osu-osr',
    name: 'osu! Replay Parser',
    stage: 'replay_parser',
    version: '1.0.0',
    description: '导入 osu!mania 4K .osr 回放。',
    language: 'Python',
    enabled: true,
    trusted: true,
  },
  {
    id: 'auto-chart-parser',
    name: '自动谱面解析器',
    stage: 'chart_parser',
    version: '1.0.0',
    description: '按 .mc 与 .osu 格式自动分派 4K 解析器。',
    language: 'Python',
    enabled: true,
    trusted: true,
  },
  {
    id: 'malody-mc',
    name: 'Malody .mc Chart Parser',
    stage: 'chart_parser',
    version: '1.0.0',
    description: '读取 4K Key 模式谱面并生成规范化时间轴。',
    language: 'Python',
    enabled: true,
    trusted: true,
  },
  {
    id: 'osu-osu',
    name: 'osu!mania .osu Chart Parser',
    stage: 'chart_parser',
    version: '1.0.0',
    description: '读取 Mode=3、CircleSize=4 谱面。',
    language: 'Python',
    enabled: true,
    trusted: true,
  },
  {
    id: 'replay-alignment',
    name: '回放与谱面对齐',
    stage: 'alignment',
    version: '2.0.0',
    description: '验证回放与谱面的逐 note 时间轴对齐。',
    language: 'Python',
    enabled: true,
    trusted: true,
  },
  {
    id: 'note-gap-segmenter',
    name: '空白区间切段器',
    stage: 'segmenter',
    version: '1.0.0',
    description: '按无 note 空档切分并保留首尾空白。',
    language: 'Python',
    enabled: true,
    trusted: true,
  },
  {
    id: 'difficulty-rank-truncate',
    name: '难度排序预算截断',
    stage: 'selector',
    version: '1.0.0',
    description: 'ACC 筛选后，按难度预算选择完整片段。',
    language: 'Python',
    enabled: true,
    trusted: true,
  },
];

const PAGE_INFO: Record<Page, { title: string }> = {
  exclusions: {
    title: '数据排除中心',
  },
  overview: {
    title: '能力分析总览',
  },
  scan: {
    title: '扫描与分析',
  },
  modules: {
    title: '模块与参数',
  },
  history: {
    title: '分析历史',
  },
  tasks: {
    title: '任务中心',
  },
};

const MODULE_IO_TYPES: Record<string, [string, string]> = {
  replay_parser: ['ReplayFilePayload', 'CanonicalReplay'],
  chart_parser: ['ChartFilePayload', 'CanonicalChart'],
  alignment: ['ChartReplayPair', 'PerNoteAlignment'],
  classifier: ['CanonicalChart', 'RawPatternIntervals'],
  segmenter: ['PatternNoteInterval', 'OrderedFragments'],
  difficulty: ['FragmentNotes', 'RcLnDifficulty'],
  rc_accuracy: ['RcAlignmentObservations', 'AccuracyFraction'],
  ln_accuracy: ['LnAlignmentObservations', 'AccuracyFraction'],
  selector: ['CandidateFragments', 'SelectedFragmentIds'],
  fusion: ['SelectedFragments', 'CompositeScore'],
};

function moduleStageLabel(stage: string): string {
  if (stage === 'alignment') return '回放对齐';
  return STAGE_LABELS[stage] || stage;
}

function moduleIoLabel(module: ModuleDefinition): string {
  const [defaultInput, defaultOutput] = MODULE_IO_TYPES[module.stage] || ['StageInput', 'StageOutput'];
  return `输入 ${module.input_type || defaultInput} → 输出 ${module.output_type || defaultOutput}`;
}

function normalizeParameters(value: unknown): AnalysisParameters {
  const saved = objectOf(value);
  const budgets = objectOf(saved.budgets);
  const sub = objectOf(budgets.sub);
  const parent = objectOf(budgets.parent);
  return {
    min_accuracy: numeric(saved.min_accuracy) ?? DEFAULT_PARAMETERS.min_accuracy,
    break_gap_seconds: numeric(saved.break_gap_seconds) ?? DEFAULT_PARAMETERS.break_gap_seconds,
    min_segment_seconds: numeric(saved.min_segment_seconds) ?? DEFAULT_PARAMETERS.min_segment_seconds,
    difficulty_od: numeric(saved.difficulty_od) ?? null,
    burst_max_seconds: numeric(saved.burst_max_seconds) ?? DEFAULT_PARAMETERS.burst_max_seconds,
    regular_max_seconds: numeric(saved.regular_max_seconds) ?? DEFAULT_PARAMETERS.regular_max_seconds,
    miss_windows_ms: Array.isArray(saved.miss_windows_ms)
      && saved.miss_windows_ms.some((item) => item === 50 || item === 100 || item === 200)
      ? [...new Set(saved.miss_windows_ms
          .map(numeric)
          .filter((item): item is number => item === 50 || item === 100 || item === 200))]
          .sort((left, right) => left - right) as Array<50 | 100 | 200>
      : DEFAULT_PARAMETERS.miss_windows_ms,
    weight_by: saved.weight_by === 'notes' ? 'notes' : 'duration',
    joined_od_weight_by: saved.joined_od_weight_by === 'duration' ? 'duration' : 'notes',
    budgets: {
      sub: {
        burst: numeric(sub.burst) ?? DEFAULT_PARAMETERS.budgets.sub.burst,
        regular: numeric(sub.regular) ?? DEFAULT_PARAMETERS.budgets.sub.regular,
        endurance: numeric(sub.endurance) ?? DEFAULT_PARAMETERS.budgets.sub.endurance,
      },
      parent: {
        burst: numeric(parent.burst) ?? DEFAULT_PARAMETERS.budgets.parent.burst,
        regular: numeric(parent.regular) ?? DEFAULT_PARAMETERS.budgets.parent.regular,
        endurance: numeric(parent.endurance) ?? DEFAULT_PARAMETERS.budgets.parent.endurance,
      },
    },
  };
}

function formatPackedMalodyVersion(value: number | undefined): string {
  if (value === undefined || !Number.isInteger(value) || value < 0) return '未知';
  return `${(value >>> 16) & 0xff}.${(value >>> 8) & 0xff}.${value & 0xff}`;
}

function useResultData(result: AnalysisResult | null, example: boolean) {
  return useMemo(() => {
    if (result) return result;
    if (example) {
      return {
        analysis_id: 'preview',
        player_name: '示例玩家',
        dimensions: SAMPLE_DIMENSIONS,
        segments: SAMPLE_SEGMENTS,
        exclusions: SAMPLE_EXCLUSIONS,
        summary: {
          coverage: 0.94,
          effective_seconds: 940,
          target_seconds: 1000,
          segment_count: 48,
          replay_count: 19,
          chart_count: 16,
        },
      } satisfies AnalysisResult;
    }
    return null;
  }, [result, example]);
}

function App() {
  const [page, setPage] = useState<Page>('overview');
  const currentPageRef = useRef<Page>(page);
  currentPageRef.current = page;
  const [health, setHealth] = useState<boolean | null>(null);
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_SETTINGS);
  const [dataSources, setDataSources] = useState<DataSourceChoice[]>([]);
  const [modules, setModules] = useState<ModuleDefinition[]>([]);
  const [moduleCandidates, setModuleCandidates] = useState<ModuleCandidate[]>([]);
  const [moduleTrustBusy, setModuleTrustBusy] = useState('');
  const [moduleTrustError, setModuleTrustError] = useState('');
  const [moduleSelection, setModuleSelection] = useState<ModuleSelection>({});
  const [moduleParameters, setModuleParameters] = useState<ModuleParameterValues>({});
  const [fusionMode, setFusionMode] = useState<'weighted' | 'recomputed' | 'compare'>('weighted');
  const [parameters, setParameters] = useState<AnalysisParameters>(DEFAULT_PARAMETERS);
  const [scan, setScan] = useState<ScanView | null>(null);
  const [legacyConfirmations, setLegacyConfirmations] = useState<Record<string, LegacyConfirmationForm>>({});
  const [playerSelection, setPlayerSelection] = useState<PlayerIdentitySelection>({ keys: [], confirmed: false });
  const [scanBusy, setScanBusy] = useState(false);
  const [analysisBusy, setAnalysisBusy] = useState(false);
  const [progress, setProgress] = useState(0);
  const [taskLabel, setTaskLabel] = useState('');
  const [taskError, setTaskError] = useState('');
  const [settingsError, setSettingsError] = useState('');
  const [settingsSaved, setSettingsSaved] = useState(false);
  const [realResult, setRealResult] = useState<AnalysisResult | null>(null);
  const [historyData, setHistoryData] = useState<AnalysisHistoryPage | null>(null);
  const [historyOffset, setHistoryOffset] = useState(0);
  const [historyRefreshToken, setHistoryRefreshToken] = useState(0);
  const [historyBusy, setHistoryBusy] = useState(false);
  const [historyError, setHistoryError] = useState('');
  const [jobData, setJobData] = useState<JobPage | null>(null);
  const [jobOffset, setJobOffset] = useState(0);
  const [jobBusy, setJobBusy] = useState(false);
  const [jobError, setJobError] = useState('');
  const [resultOpenError, setResultOpenError] = useState('');
  const [selectedJob, setSelectedJob] = useState<JobRecord | null>(null);
  const [selectedJobDetails, setSelectedJobDetails] = useState<JsonRecord | null>(null);
  const [jobOperationId, setJobOperationId] = useState('');
  const [jobOperationError, setJobOperationError] = useState('');
  const jobListGeneration = useRef(0);
  const jobListFlight = useRef<{ offset: number; promise: Promise<JobPage> } | null>(null);
  const jobListRefresh = useRef<(() => void) | null>(null);
  const jobDetailsRequest = useRef(0);
  const resultOpenRequest = useRef(0);
  const [showExample, setShowExample] = useState(false);
  const result = useResultData(realResult, showExample);
  const showOverviewTask = page === 'overview' && !result;
  const modulesToShow = useMemo(() => {
    const available = modules.length ? modules : SAMPLE_MODULES;
    const knownIds = new Set(available.map((module) => module.id));
    return [
      ...available,
      ...BUILTIN_STAGE_MODULES.filter((module) => !knownIds.has(module.id)),
    ];
  }, [modules]);

  useEffect(() => {
    let mounted = true;
    getHealth()
      .then((healthy) => mounted && setHealth(healthy))
      .catch(() => mounted && setHealth(false));
    getSettings()
      .then((loaded) => {
        if (!mounted) return;
        setSettings({ replay_dir: loaded.replay_dir, chart_dir: loaded.chart_dir });
        setParameters(normalizeParameters(loaded.parameters));
        setModuleSelection(objectOf(loaded.module_selection) as ModuleSelection);
        setModuleParameters(loaded.module_parameters);
        setFusionMode(
          loaded.compare_fusion === true || loaded.fusion_mode === 'compare'
            ? 'compare'
            : loaded.fusion_mode === 'recomputed' ? 'recomputed' : 'weighted',
        );
      })
      .catch(() => undefined);
    getDataSources()
      .then((sources) => mounted && setDataSources(sources))
      .catch(() => undefined);
    getModules()
      .then((loaded) => mounted && setModules(loaded))
      .catch(() => undefined);
    getModuleCandidates()
      .then((loaded) => mounted && setModuleCandidates(loaded))
      .catch(() => undefined);
    return () => {
      mounted = false;
    };
  }, []);

  useEffect(() => {
    const scanId = readActiveScanId();
    if (!scanId) return;
    let active = true;
    setPage('scan');
    setScanBusy(true);
    setTaskError('');

    const updateScan = (current: ScanView) => {
      if (!active) return;
      setScan(current);
      if (typeof current.progress === 'number') setProgress(current.progress);
      setTaskLabel(current.message || '正在匹配回放与谱面…');
    };

    const resumeScan = async () => {
      try {
        const initial = await getScanUntilAvailable(scanId, () => active);
        if (!initial || !active) return;
        const current = await pollScanUntilTerminal(
          scanId,
          initial,
          updateScan,
          () => active,
        );
        if (!current || !active) return;
        if (isFailure(current.status)) {
          setTaskError(current.message || '目录扫描失败。');
        } else {
          setProgress(100);
          setTaskLabel('目录扫描完成');
        }
      } catch (error) {
        if (active) setTaskError(messageOf(error));
      } finally {
        if (active) setScanBusy(false);
      }
    };

    void resumeScan();
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    const jobId = readActiveAnalysisJobId();
    if (!jobId) return;
    let active = true;
    getJobProgress(jobId)
      .then((job) => {
        if (!active) return;
        if (isTerminal(getStatus(job))) {
          saveActiveAnalysisJobId(null);
          jobListRefresh.current?.();
          return;
        }
        void handleResumeAnalysis({
          id: jobId,
          task_type: 'analysis',
          status: getStatus(job),
          progress: getProgress(job) ?? 0,
          message: getJobMessage(job),
          error: textOf(job.error),
          created_at: textOf(job.created_at),
          updated_at: textOf(job.updated_at),
          scan_id: textOf(job.scan_id),
          player_name: textOf(job.player_name),
          analysis_id: getJobAnalysisId(job) || null,
          cancelable: job.cancelable === true,
          deletable: job.deletable === true,
        });
      })
      .catch(() => {
        if (active) {
          setJobOperationError('暂时无法读取上次分析任务；任务记录仍保留，可在任务中心查看或重试。');
          setPage('tasks');
        }
      });
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (page !== 'history') return;
    let active = true;
    setHistoryBusy(true);
    setHistoryError('');
    getAnalysisHistory(20, historyOffset)
      .then((loaded) => active && setHistoryData(loaded))
      .catch((error) => active && setHistoryError(messageOf(error)))
      .finally(() => active && setHistoryBusy(false));
    return () => {
      active = false;
    };
  }, [page, historyOffset, historyRefreshToken]);

  useEffect(() => {
    if (page !== 'tasks' && !showOverviewTask) return;
    const generation = ++jobListGeneration.current;
    let active = true;
    let timer: ReturnType<typeof window.setTimeout> | undefined;
    let loading = false;
    let refreshQueued = false;
    let activeJobsFound = jobData?.items.some((job) => !isTerminal(job.status)) ?? false;

    const scheduleNextPoll = (delay: number) => {
      if (!active || !activeJobsFound) return;
      timer = window.setTimeout(() => {
        timer = undefined;
        void loadJobs();
      }, delay);
    };

    const loadJobs = async () => {
      if (!active || generation !== jobListGeneration.current) return;
      if (loading) {
        refreshQueued = true;
        return;
      }
      loading = true;
      setJobBusy(true);
      setJobError('');
      try {
        while (active && generation === jobListGeneration.current) {
          const currentFlight = jobListFlight.current ?? (() => {
            const promise = getJobs(50, jobOffset);
            const flight = { offset: jobOffset, promise };
            jobListFlight.current = flight;
            promise.then(
              () => { if (jobListFlight.current === flight) jobListFlight.current = null; },
              () => { if (jobListFlight.current === flight) jobListFlight.current = null; },
            );
            return flight;
          })();

          let loaded: JobPage;
          try {
            loaded = await currentFlight.promise;
          } catch (error) {
            if (currentFlight.offset !== jobOffset) continue;
            throw error;
          }
          if (currentFlight.offset !== jobOffset) continue;
          activeJobsFound = loaded.items.some((job) => !isTerminal(job.status));
          setJobData(loaded);
          scheduleNextPoll(1500);
          break;
        }
      } catch (error) {
        if (active && generation === jobListGeneration.current) setJobError(messageOf(error));
        scheduleNextPoll(3000);
      } finally {
        loading = false;
        if (!active || generation !== jobListGeneration.current) return;
        setJobBusy(false);
        if (refreshQueued) {
          refreshQueued = false;
          if (timer !== undefined) {
            window.clearTimeout(timer);
            timer = undefined;
          }
          void loadJobs();
        }
      }
    };

    const refresh = () => {
      if (!active) return;
      if (timer !== undefined) {
        window.clearTimeout(timer);
        timer = undefined;
      }
      if (loading || jobListFlight.current) {
        refreshQueued = true;
        return;
      }
      void loadJobs();
    };
    jobListRefresh.current = refresh;
    void loadJobs();
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
      if (jobListRefresh.current === refresh) jobListRefresh.current = null;
      if (jobListGeneration.current === generation) jobListGeneration.current += 1;
    };
  }, [page, jobOffset, showOverviewTask]);

  const activeJob = jobData?.items.find((job) => !isTerminal(job.status)) ?? null;
  useEffect(() => {
    if (!selectedJob || !jobData) return;
    const latest = jobData.items.find((item) => item.id === selectedJob.id);
    if (latest) setSelectedJob((current) => current?.id === latest.id ? { ...current, ...latest } : current);
  }, [jobData, selectedJob?.id]);

  useEffect(() => {
    if (!modulesToShow.length) return;
    setModuleSelection((current) => {
      const next = { ...current };
      let changed = false;
      const stages = new Set(modulesToShow.map((module) => module.stage));
      stages.forEach((stage) => {
        const stageModules = modulesToShow.filter((module) => module.stage === stage);
        if (!stageModules.some((module) => module.id === next[stage])) {
          const initial = stageModules[0];
          if (initial) {
            next[stage] = initial.id;
            changed = true;
          }
        }
      });
      return changed ? next : current;
    });
  }, [modulesToShow, moduleSelection]);

  const currentPage = PAGE_INFO[page];

  async function handleSaveSettings() {
    setSettingsError('');
    setSettingsSaved(false);
    try {
      await putSettings({
        ...settings,
        parameters,
        module_selection: moduleSelection,
        module_parameters: moduleParameters,
        compare_fusion: fusionMode === 'compare',
        fusion_mode: fusionMode,
      });
      setSettingsSaved(true);
      window.setTimeout(() => setSettingsSaved(false), 2400);
    } catch (error) {
      setSettingsError(messageOf(error));
    }
  }

  async function handleModuleTrust(module: ModuleCandidate) {
    setModuleTrustBusy(module.id);
    setModuleTrustError('');
    try {
      if (module.trusted) await untrustModule(module.id);
      else await trustModule(module.id);
      const [loadedModules, loadedCandidates] = await Promise.all([
        getModules(),
        getModuleCandidates(),
      ]);
      setModules(loadedModules);
      setModuleCandidates(loadedCandidates);
    } catch (error) {
      setModuleTrustError(messageOf(error));
    } finally {
      setModuleTrustBusy('');
    }
  }

  async function handleScan(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!settings.replay_dir.trim() || !settings.chart_dir.trim()) {
      setTaskError('请先填写回放目录与谱面根目录。');
      return;
    }
    setTaskError('');
    saveActiveScanId(null);
    setScan(null);
    setPlayerSelection({ keys: [], confirmed: false });
    setScanBusy(true);
    setProgress(3);
    setTaskLabel('正在提交目录扫描…');
    try {
      const started = await createScan({
        replay_dir: settings.replay_dir.trim(),
        chart_dir: settings.chart_dir.trim(),
        module_selection: moduleSelection,
        module_parameters: moduleParameters,
        legacy_confirmations: Object.entries(legacyConfirmations).flatMap(([replayPath, form]) => {
          const keycodes = form.keycodes.map((value) => Number(value));
          const validKeys = keycodes.length === 4
            && keycodes.every((value) => Number.isInteger(value) && value > 0)
            && new Set(keycodes).size === 4;
          if (!form.player_name.trim() || !validKeys) return [];
          return [{
            replay_path: replayPath,
            file_sha256: form.file_sha256,
            player_name: form.player_name.trim(),
            user_id: form.user_id.trim() ? Number(form.user_id) : null,
            ...(form.miss_window_rule ? { miss_window_rule: form.miss_window_rule } : {}),
            identity_confirmed: form.identity_confirmed,
            judge_level_c_confirmed: form.judge_level_c_confirmed,
            pro_judge: false,
            no_custom_judge_confirmed: form.no_custom_judge_confirmed,
            mods_confirmed: form.mods_confirmed,
            key_to_lane: Object.fromEntries(keycodes.map((keycode, lane) => [String(keycode), lane])),
          }];
        }),
      });
      if (!started.scan_id) {
        if (started.players.length) {
          setScan(started);
          setTaskLabel('目录扫描完成');
          setProgress(100);
          return;
        }
        throw new Error('扫描接口未返回 scan_id。');
      }
      saveActiveScanId(started.scan_id);
      setScan(started);
      const current = await pollScanUntilTerminal(started.scan_id, started, (latest) => {
        setScan(latest);
        if (typeof latest.progress === 'number') setProgress(latest.progress);
        setTaskLabel(latest.message || '正在匹配回放与谱面…');
      });
      if (!current) return;
      if (isFailure(current.status)) throw new Error(current.message || '目录扫描失败。');
      setProgress(100);
      setTaskLabel('目录扫描完成');
    } catch (error) {
      setTaskError(messageOf(error));
    } finally {
      setScanBusy(false);
    }
  }

  async function handleResumeScan(scanId: string) {
    if (scanBusy || analysisBusy) return;
    setPage('scan');
    setTaskError('');
    setScan(null);
    setPlayerSelection({ keys: [], confirmed: false });
    setScanBusy(true);
    saveActiveScanId(scanId);
    try {
      const initial = await getScanUntilAvailable(scanId, () => true);
      if (!initial) return;
      setScan(initial);
      setProgress(initial.progress ?? 0);
      setTaskLabel(initial.message || '正在匹配回放与谱面…');

      if (isTerminal(initial.status)) {
        saveActiveScanId(null);
        if (isFailure(initial.status)) {
          setTaskError(initial.message || '目录扫描失败。');
        } else {
          setProgress(100);
          setTaskLabel('目录扫描完成');
        }
        return;
      }

      const current = await pollScanUntilTerminal(
        scanId,
        initial,
        (latest) => {
          setScan(latest);
          if (typeof latest.progress === 'number') setProgress(latest.progress);
          setTaskLabel(latest.message || '正在匹配回放与谱面…');
        },
      );
      if (!current) return;
      if (isFailure(current.status)) {
        setTaskError(current.message || '目录扫描失败。');
      } else {
        setProgress(100);
        setTaskLabel('目录扫描完成');
      }
    } catch (error) {
      setTaskError(messageOf(error));
    } finally {
      setScanBusy(false);
    }
  }

  async function handleDeleteScan(scanId: string) {
    await deleteScan(scanId);
    jobListRefresh.current?.();
  }

  async function handleRecentScanCancel(scanId: string) {
    await cancelScan(scanId);
    jobListRefresh.current?.();
  }

  async function handleRecentScanDelete(scanId: string) {
    await handleDeleteScan(scanId);
  }

  async function handleDeleteAnalysis(analysisId: string) {
    await deleteAnalysis(analysisId);
    setHistoryRefreshToken((token) => token + 1);
    jobListRefresh.current?.();
  }

  async function handleAnalyze() {
    if (analysisBusy || scanBusy) return;
    if (!scan?.scan_id || !isSuccess(scan.status) || !playerSelection.keys.length || !playerSelection.confirmed) {
      setTaskError('请先完成目录扫描，勾选分析身份并核对名称与 player keys 后确认。');
      return;
    }
    if (playerSelection.keys.some((key) => !scan.players.some((player) => player.key === key))) {
      setTaskError('所选身份已不在当前扫描结果中，请重新选择并确认。');
      return;
    }
    setTaskError('');
    setAnalysisBusy(true);
    setProgress(2);
    setTaskLabel('正在创建分析任务…');
    try {
      const started = await createAnalysis({
        scan_id: scan.scan_id,
        player_keys: playerSelection.keys,
        parameters,
        module_selection: moduleSelection,
        module_parameters: moduleParameters,
        compare_fusion: fusionMode === 'compare',
      });
      const analysisId = textOf(started.analysis_id);
      if (analysisId) {
        setTaskLabel('正在读取分析结果…');
        setProgress(96);
        setRealResult(await getAnalysis(analysisId));
        setShowExample(false);
        setPage('overview');
        setProgress(100);
        return;
      }
      const jobId = textOf(started.job_id) || textOf(started.id);
      if (!jobId) {
        const inline = normalizeAnalysis(started);
        if (inline.dimensions.length) {
          setRealResult(inline);
          setShowExample(false);
          setPage('overview');
          setProgress(100);
          return;
        }
        throw new Error('分析接口未返回 job_id 或 analysis_id。');
      }
      saveActiveAnalysisJobId(jobId);
      jobListRefresh.current?.();

      let attempt = 0;
      for (;;) {
        const job = await getJobProgress(jobId);
        const status = getStatus(job);
        setProgress(getProgress(job) ?? Math.min(95, 6 + attempt * 0.8));
        setTaskLabel(getJobMessage(job) || '正在计算有效片段与能力值…');
        if (isFailure(status)) throw new Error(textOf(job.message) || '分析任务失败。');
        const resultId = getJobAnalysisId(job);
        if (resultId && isSuccess(status)) {
          setTaskLabel('正在读取分析结果…');
          setRealResult(await getAnalysis(resultId));
          setShowExample(false);
          setPage('overview');
          setProgress(100);
          saveActiveAnalysisJobId(null);
          jobListRefresh.current?.();
          return;
        }
        const inlineResult = normalizeAnalysis(job.result ?? job.data);
        if (inlineResult.dimensions.length && isSuccess(status)) {
          setRealResult(inlineResult);
          setShowExample(false);
          setPage('overview');
          setProgress(100);
          saveActiveAnalysisJobId(null);
          jobListRefresh.current?.();
          return;
        }
        attempt += 1;
        await pause(900);
      }
    } catch (error) {
      setTaskError(messageOf(error));
    } finally {
      setAnalysisBusy(false);
      jobListRefresh.current?.();
    }
  }

  async function handleCancelJob(jobId: string) {
    await cancelJob(jobId);
    jobListRefresh.current?.();
  }

  async function handleDeleteJob(job: JobRecord) {
    if (job.task_type === 'scan') await deleteScan(job.id);
    else if (job.analysis_id) await deleteAnalysis(job.analysis_id);
    else await deleteJob(job.id);
    if (selectedJob?.id === job.id) closeJobDetails();
    jobListRefresh.current?.();
    setHistoryRefreshToken((token) => token + 1);
  }

  async function handleOpenJob(job: JobRecord) {
    const requestId = ++jobDetailsRequest.current;
    setSelectedJob(job);
    setSelectedJobDetails(null);
    setJobOperationError('');
    try {
      const fullJob = await getJob(job.id);
      if (requestId !== jobDetailsRequest.current) return;
      const merged = { ...job, ...fullJob } as JobRecord;
      setSelectedJob(merged);
      if (merged.task_type === 'scan' && merged.scan_id) {
        const scanDetails = await getScan(merged.scan_id);
        if (requestId !== jobDetailsRequest.current) return;
        setSelectedJobDetails(scanDetails as unknown as JsonRecord);
      } else {
        setSelectedJobDetails(fullJob);
      }
    } catch (error) {
      if (requestId === jobDetailsRequest.current) setJobOperationError(messageOf(error));
    }
  }

  function closeJobDetails() {
    jobDetailsRequest.current += 1;
    setSelectedJob(null);
    setSelectedJobDetails(null);
    setJobOperationError('');
  }

  async function handleResumeAnalysis(job: JobRecord) {
    if (analysisBusy) return;
    if (isFailure(job.status)) {
      setJobOperationError('');
      setJobOperationId(job.id);
      try {
        await resumeAnalysisJob(job.id);
        jobListRefresh.current?.();
        void trackAnalysisJob(job.id);
      } catch (error) {
        setJobOperationError(messageOf(error));
      } finally {
        setJobOperationId('');
      }
      return;
    }
    void trackAnalysisJob(job.id);
  }

  async function trackAnalysisJob(jobId: string) {
    if (analysisBusy) return;
    saveActiveAnalysisJobId(jobId);
    setAnalysisBusy(true);
    setTaskError('');
    setPage('scan');
    try {
      for (;;) {
        const current = await getJobProgress(jobId);
        const status = getStatus(current);
        setProgress(getProgress(current) ?? 0);
        setTaskLabel(getJobMessage(current));
        if (isFailure(status)) {
          saveActiveAnalysisJobId(null);
          setTaskError(textOf(current.error) || textOf(current.message) || '分析任务失败。');
          break;
        }
        const analysisId = getJobAnalysisId(current);
        if (analysisId && isSuccess(status)) {
          setRealResult(await getAnalysis(analysisId));
          setShowExample(false);
          setPage('overview');
          saveActiveAnalysisJobId(null);
          break;
        }
        await pause(1200);
      }
    } catch (error) {
      setTaskError(messageOf(error));
    } finally {
      setAnalysisBusy(false);
      jobListRefresh.current?.();
    }
  }

  async function handleOpenHistory(analysisId: string, source: 'history' | 'tasks' = 'history') {
    const sequence = ++resultOpenRequest.current;
    setTaskError('');
    if (source === 'tasks') setResultOpenError('');
    else setHistoryError('');
    try {
      const restored = await getAnalysis(analysisId);
      if (
        sequence !== resultOpenRequest.current
        || !['history', 'tasks'].includes(currentPageRef.current)
      ) return;
      setRealResult(restored);
      setShowExample(false);
      setPage('overview');
    } catch (error) {
      if (sequence === resultOpenRequest.current) {
        const message = messageOf(error);
        if (source === 'tasks') setResultOpenError(message);
        else setHistoryError(message);
      }
    }
  }

  function openExample() {
    setRealResult(null);
    setShowExample(true);
    setPage('overview');
  }

  return (
    <div className="app-frame">
      <a className="skip-link" href="#main-content">跳到主要内容</a>
      <Sidebar page={page} onNavigate={setPage} />
      <div className="app-main">
        <header className="topbar">
          <div className="topbar-heading">
            <h1>{currentPage.title}</h1>
          </div>
          <div className="topbar-actions">
            {page !== 'modules' && (
              <button className="button button-secondary topbar-settings" aria-label="分析配置" title="分析配置" onClick={() => setPage('modules')} type="button">
                <Settings2 size={16} /> 分析配置
              </button>
            )}
            <AppearanceToggle />
            <div className={`local-status ${health === true ? 'is-online' : health === false ? 'is-offline' : ''}`}>
              <span className="status-dot" />
              {health === true ? '服务已连接' : health === false ? '服务未连接' : '正在连接'}
            </div>
            <button className="icon-button" type="button" title="服务状态" onClick={() => getHealth().then(setHealth).catch(() => setHealth(false))}>
              <RefreshCw size={16} />
            </button>
          </div>
        </header>

        <main id="main-content" className="page-content" tabIndex={-1}>
          {page === 'overview' && (
            result ? (
              <ResultExplorer
                result={result}
                isExample={showExample}
                onOpenScan={() => setPage('scan')}
                onClearExample={() => setShowExample(false)}
              />
            ) : (
              <EmptyOverview
                onScan={() => setPage('scan')}
                onExample={openExample}
                onTasks={() => setPage('tasks')}
                activeJob={activeJob}
              />
            )
          )}

          {page === 'scan' && (
            <ScanWorkspace
              settings={settings}
              setSettings={setSettings}
              dataSources={dataSources}
              scan={scan}
              legacyConfirmations={legacyConfirmations}
              setLegacyConfirmations={setLegacyConfirmations}
              playerSelection={playerSelection}
              setPlayerSelection={setPlayerSelection}
              scanBusy={scanBusy}
              analysisBusy={analysisBusy}
              onResumeScan={handleResumeScan}
              onCancelScan={handleRecentScanCancel}
              onDeleteScan={handleRecentScanDelete}
              progress={progress}
              taskLabel={taskLabel}
              taskError={taskError}
              onScan={handleScan}
              onAnalyze={handleAnalyze}
              onSaveSettings={handleSaveSettings}
              settingsError={settingsError}
              settingsSaved={settingsSaved}
              parameterSummary={parameters}
              onOpenModules={() => setPage('modules')}
            />
          )}

          {page === 'modules' && (
            <ModuleSettings
              modules={modulesToShow}
              selection={moduleSelection}
              setSelection={setModuleSelection}
              moduleParameters={moduleParameters}
              setModuleParameters={setModuleParameters}
              fusionMode={fusionMode}
              setFusionMode={setFusionMode}
              parameters={parameters}
              setParameters={setParameters}
              onSaveSettings={handleSaveSettings}
              settingsSaved={settingsSaved}
              settingsError={settingsError}
              onOpenScan={() => setPage('scan')}
              liveModules={modules.length > 0}
              candidates={moduleCandidates}
              trustBusyId={moduleTrustBusy}
              trustError={moduleTrustError}
              onToggleTrust={handleModuleTrust}
            />
          )}

          {page === 'exclusions' && <ExclusionManager />}
          {page === 'history' && (
            <AnalysisHistoryWorkspace
              data={historyData}
              busy={historyBusy}
              error={historyError}
              offset={historyOffset}
              onOffsetChange={setHistoryOffset}
              onRefresh={() => setHistoryRefreshToken((value) => value + 1)}
              onOpen={handleOpenHistory}
              onDelete={async (analysisId) => {
                setHistoryError('');
                try { await handleDeleteAnalysis(analysisId); }
                catch (error) { setHistoryError(messageOf(error)); }
              }}
            />
          )}
          {page === 'tasks' && (
            <TaskCenter
              data={jobData}
              busy={jobBusy}
              error={jobError}
              operationError={jobOperationError}
              resultOpenError={resultOpenError}
              offset={jobOffset}
              operationId={jobOperationId}
              onOffsetChange={setJobOffset}
              onRefresh={() => jobListRefresh.current?.()}
              onOpen={(job) => void handleOpenJob(job)}
              onCancel={async (job) => {
                setJobOperationError('');
                setJobOperationId(job.id);
                try { await handleCancelJob(job.id); }
                catch (error) { setJobOperationError(messageOf(error)); }
                finally { setJobOperationId(''); }
              }}
              onDelete={async (job) => {
                setJobOperationError('');
                setJobOperationId(job.id);
                try { await handleDeleteJob(job); }
                catch (error) { setJobOperationError(messageOf(error)); }
                finally { setJobOperationId(''); }
              }}
              onResumeAnalysis={(job) => void handleResumeAnalysis(job)}
              onOpenAnalysis={(analysisId) => void handleOpenHistory(analysisId, 'tasks')}
            />
          )}
          {selectedJob && (
            <JobDetailsDialog
              job={selectedJob}
              details={selectedJobDetails}
              error={jobOperationError}
              operationId={jobOperationId}
              onClose={closeJobDetails}
              onOpenAnalysis={(analysisId) => void handleOpenHistory(analysisId, 'tasks')}
              onResumeAnalysis={(job) => void handleResumeAnalysis(job)}
            />
          )}
          <div className="page-footer">
            <span><ShieldCheck size={14} /> 数据仅在本机目录中读取</span>
            <span>本地分析 · 4K ONLY</span>
          </div>
        </main>
      </div>
    </div>
  );
}

function Sidebar({ page, onNavigate }: { page: Page; onNavigate: (page: Page) => void }) {
  const links: { id: Page; label: string; icon: typeof LayoutDashboard }[] = [
    { id: 'overview', label: '能力总览', icon: LayoutDashboard },
    { id: 'scan', label: '扫描与分析', icon: ScanSearch },
    { id: 'modules', label: '模块与参数', icon: Blocks },
    { id: 'tasks', label: '任务中心', icon: FileClock },
    { id: 'history', label: '分析历史', icon: Clock3 },
    { id: 'exclusions', label: '数据排除', icon: ShieldCheck },
  ];

  return (
    <aside className="command-nav" aria-label="工作区导航">
      <div className="brand-lockup">
        <div className="brand-icon"><Activity size={19} strokeWidth={2} /></div>
        <div>
          <div className="brand-title">MalodyV<span>Metrics · 4K</span></div>
        </div>
      </div>
      <nav className="primary-nav" aria-label="主导航">
        {links.map(({ id, label, icon: Icon }) => (
          <button
            key={id}
            className={`nav-item ${page === id ? 'active' : ''}`}
            onClick={() => onNavigate(id)}
            aria-current={page === id ? 'page' : undefined}
            type="button"
          >
            <Icon size={18} />
            <span>{label}</span>
          </button>
        ))}
      </nav>
      <div className="navigation-footer"><span />本地工作空间</div>
    </aside>
  );
}

function EmptyOverview({ onScan, onExample, onTasks, activeJob }: {
  onScan: () => void;
  onExample: () => void;
  onTasks: () => void;
  activeJob: JobRecord | null;
}) {
  return (
    <div className="empty-workspace">
      <section className="empty-overview-intro" aria-labelledby="empty-overview-title">
        <h2 id="empty-overview-title">从本地回放开始</h2>
        <div className="empty-actions">
          <button className="button button-primary" onClick={onScan} type="button"><ScanSearch size={17} />扫描回放目录<ArrowRight size={15} /></button>
          <button className="button button-quiet" onClick={onTasks} type="button"><FileClock size={16} />查看任务</button>
          <button className="button button-quiet empty-example-action" onClick={onExample} type="button"><Sparkles size={16} />示例数据</button>
        </div>
      </section>
      {activeJob && <OverviewTaskPanel job={activeJob} onOpen={onTasks} />}
    </div>
  );
}

function ScanWorkspace(props: {
  settings: AppSettings;
  setSettings: (settings: AppSettings) => void;
  dataSources: DataSourceChoice[];
  scan: ScanView | null;
  legacyConfirmations: Record<string, LegacyConfirmationForm>;
  setLegacyConfirmations: (value: Record<string, LegacyConfirmationForm>) => void;
  playerSelection: PlayerIdentitySelection;
  setPlayerSelection: (value: PlayerIdentitySelection) => void;
  scanBusy: boolean;
  analysisBusy: boolean;
  onResumeScan: (scanId: string) => void;
  onCancelScan: (scanId: string) => Promise<void>;
  onDeleteScan: (scanId: string) => Promise<void>;
  progress: number;
  taskLabel: string;
  taskError: string;
  onScan: (event: FormEvent<HTMLFormElement>) => void;
  onAnalyze: () => void;
  onSaveSettings: () => void;
  settingsError: string;
  settingsSaved: boolean;
  parameterSummary: AnalysisParameters;
  onOpenModules: () => void;
}) {
  const { settings, setSettings, scan } = props;
  const [fileQuery, setFileQuery] = useState('');
  const [fileOffset, setFileOffset] = useState(0);
  const [scanFiles, setScanFiles] = useState<ScanFile[]>(scan?.files ?? []);
  const [scanFileTotal, setScanFileTotal] = useState(scan?.file_count ?? scan?.files.length ?? 0);
  const [scanFilesBusy, setScanFilesBusy] = useState(false);
  const [legacyFiles, setLegacyFiles] = useState<ScanFile[]>([]);
  const [legacyFileTotal, setLegacyFileTotal] = useState(0);
  const [legacyPage, setLegacyPage] = useState(0);
  const legacyPageSize = 6;
  const legacyPageCount = Math.ceil(legacyFileTotal / legacyPageSize);
  const visibleLegacyFiles = legacyFiles.slice(
    legacyPage * legacyPageSize,
    (legacyPage + 1) * legacyPageSize,
  );
  const readyLegacyConfirmationCount = legacyFiles.filter((file) => {
    const form = props.legacyConfirmations[file.replay_path || ''];
    if (!form) return false;
    const keycodes = form.keycodes.map((value) => Number(value));
    const requiresMissWindowChoice = file.legacy_metadata?.client_version === 0x060320;
    return form.player_name.trim()
      && form.file_sha256.length === 64
      && form.file_sha256 === file.legacy_metadata?.file_sha256
      && keycodes.length === 4
      && keycodes.every((value) => Number.isInteger(value) && value > 0)
      && new Set(keycodes).size === 4
      && form.identity_confirmed
      && form.judge_level_c_confirmed
      && form.pro_judge === false
      && form.no_custom_judge_confirmed
      && form.mods_confirmed
      && (!requiresMissWindowChoice || form.miss_window_rule === 'pre_fix' || form.miss_window_rule === 'post_fix');
  }).length;
  const taskRunning = props.scanBusy || props.analysisBusy;

  useEffect(() => {
    setLegacyPage(0);
    setFileOffset(0);
  }, [fileQuery, scan?.scan_id]);

  useEffect(() => {
    if (!scan?.scan_id) {
      setScanFiles([]);
      setScanFileTotal(0);
      return;
    }
    let active = true;
    setScanFilesBusy(true);
    getScanFiles(scan.scan_id, { offset: fileOffset, limit: 200, query: fileQuery })
      .then((page) => {
        if (!active) return;
        setScanFiles(page.items);
        setScanFileTotal(page.total);
      })
      .catch(() => {
        if (active && !scan.inventory_storage_id) {
          const query = fileQuery.trim().toLowerCase();
          const files = scan.files.filter((file) => !query || `${file.replay_name ?? ''} ${file.chart_name ?? ''} ${file.player_name ?? ''} ${file.reason ?? ''}`.toLowerCase().includes(query));
          setScanFiles(files.slice(fileOffset, fileOffset + 200));
          setScanFileTotal(files.length);
        } else if (active) setScanFiles([]);
      })
      .finally(() => active && setScanFilesBusy(false));
    return () => { active = false; };
  }, [scan?.scan_id, scan?.inventory_storage_id, scan?.status, fileOffset, fileQuery]);

  useEffect(() => {
    if (!scan?.scan_id) {
      setLegacyFiles([]);
      setLegacyFileTotal(0);
      return;
    }
    let active = true;
    getScanFiles(scan.scan_id, { offset: legacyPage * legacyPageSize, limit: legacyPageSize, legacyOnly: true })
      .then((page) => {
        if (!active) return;
        setLegacyFiles(page.items);
        setLegacyFileTotal(page.total);
      })
      .catch(() => {
        if (active && !scan.inventory_storage_id) {
          const legacy = scan.files.filter((file) => file.format === 'mr' && file.replay_path);
          setLegacyFileTotal(legacy.length);
          setLegacyFiles(legacy.slice(legacyPage * legacyPageSize, (legacyPage + 1) * legacyPageSize));
        } else if (active) setLegacyFiles([]);
      });
    return () => { active = false; };
  }, [scan?.scan_id, scan?.inventory_storage_id, scan?.status, legacyPage]);

  return (
    <div className="scan-layout">
      <div className="scan-main-column">
        <RecentScans
          activeScanId={scan?.scan_id}
          busy={taskRunning}
          onCancel={props.onCancelScan}
          onDelete={props.onDeleteScan}
          onResume={props.onResumeScan}
          refreshOn={props.scanBusy}
        />
        <form className="surface scan-form" onSubmit={props.onScan}>
          <div className="surface-heading">
            <div className="section-icon purple"><FolderOpen size={18} /></div>
            <div>
              <h2>选择本地数据目录</h2>
              <p>使用本机绝对路径，多个目录用分号分隔；浏览器不会直接读取目录。</p>
            </div>
          </div>
          {props.dataSources.length > 0 && (
            <div className="source-shortcuts" aria-label="检测到的数据源">
              <span>检测到的数据源</span>
              {props.dataSources.map((source) => (
                <button
                  className="button button-quiet button-small"
                  key={source.id}
                  onClick={() => setSettings({
                    ...settings,
                    replay_dir: source.replay_dir,
                    chart_dir: source.chart_dir,
                  })}
                  type="button"
                >
                  {source.label}
                </button>
              ))}
            </div>
          )}
          <ExclusionPolicyToggle />
          <label className="field-label" htmlFor="replay-dir">回放目录 <span>必填</span></label>
          <div className="path-input-wrap">
            <HardDrive size={17} />
            <input
              id="replay-dir"
              value={settings.replay_dir}
              onChange={(event) => setSettings({ ...settings, replay_dir: event.target.value })}
              placeholder="选择 MalodyV replay 或 osu! Replays 文件夹"
              spellCheck={false}
            />
          </div>
          <label className="field-label" htmlFor="chart-dir">谱面根目录 <span>必填</span></label>
          <div className="path-input-wrap">
            <Database size={17} />
            <input
              id="chart-dir"
              value={settings.chart_dir}
              onChange={(event) => setSettings({ ...settings, chart_dir: event.target.value })}
              placeholder="选择 MalodyV chart 或 osu! Songs 文件夹"
              spellCheck={false}
            />
          </div>
          <div className="scan-form-bottom">
            <div className="form-hint"><ShieldCheck size={14} /> {readyLegacyConfirmationCount ? `旧 .mr 已确认 ${readyLegacyConfirmationCount} 份；扫描时对账` : '仅保留能够通过谱面哈希匹配的回放'}</div>
            <div className="button-row">
              <button className="button button-quiet button-small" onClick={props.onSaveSettings} type="button">
                {props.settingsSaved ? <Check size={15} /> : <Settings2 size={15} />}
                {props.settingsSaved ? '已保存' : '保存设置'}
              </button>
              <button className="button button-primary" disabled={taskRunning} type="submit">
                {props.scanBusy ? <LoaderCircle className="spin" size={16} /> : <ScanSearch size={16} />}
                {props.scanBusy ? '扫描中…' : readyLegacyConfirmationCount ? '重扫确认旧 .mr' : '开始扫描'}
              </button>
            </div>
          </div>
          {props.settingsError && <InlineError>{props.settingsError}</InlineError>}
        </form>

        {props.taskError && <InlineError>{props.taskError}</InlineError>}

        {taskRunning && (
          <div className="surface task-progress-card">
            <div className="progress-heading">
              <div className="progress-icon"><LoaderCircle className="spin" size={18} /></div>
              <div><strong>{props.analysisBusy ? '正在分析玩家能力' : '正在扫描目录'}</strong><span>{props.taskLabel || '请稍候…'}</span></div>
              <b>{formatProgress(props.progress)}</b>
            </div>
            <div className="progress-track" role="progressbar" aria-label={props.analysisBusy ? '玩家分析进度' : '扫描进度'} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.min(100, Math.max(0, props.progress))} aria-valuetext={formatProgress(props.progress)}><span style={{ width: `${Math.max(2, props.progress)}%` }} /></div>
            <div className="progress-steps">
              <span className={props.progress >= 15 ? 'done' : 'current'}><i />读取文件</span>
              <span className={props.progress >= 45 ? 'done' : props.progress >= 15 ? 'current' : ''}><i />哈希匹配</span>
              <span className={props.progress >= 80 ? 'done' : props.analysisBusy ? 'current' : ''}><i />分析片段</span>
              <span className={props.progress >= 100 ? 'done' : ''}><i />整理结果</span>
            </div>
          </div>
        )}

        {scan && !props.scanBusy && (
          <div className="surface scan-results">
            <div className="results-title-row">
              <div className="surface-heading compact">
                <div className="section-icon mint"><FileCheck2 size={18} /></div>
                <div>
                  <h2>扫描结果</h2>
                  <p>{scan.message || `任务 ${scan.scan_id.slice(0, 12)} · ${scan.status}`}</p>
                </div>
              </div>
              <button className="text-button" type="button" onClick={() => document.getElementById('replay-dir')?.focus()}>
                <FolderOpen size={14} /> 修改目录
              </button>
            </div>
            <div className="scan-stats">
              <MiniStat label="检测回放" value={formatCount(scan.replay_count ?? scanFileTotal)} icon={<FileCheck2 size={15} />} />
              <MiniStat label="哈希配对" value={formatCount(scan.matched_count)} icon={<Check size={15} />} accent="green" />
              <MiniStat label="可计分回放" value={formatCount(scan.eligible_count)} icon={<Target size={15} />} accent="blue" />
              <MiniStat label="排除回放" value={formatCount(scan.rejected_replay_count ?? scan.rejected_count)} icon={<X size={15} />} accent="amber" />
              <MiniStat label="谱面解析失败" value={formatCount(scan.rejected_chart_count ?? 0)} icon={<AlertCircle size={15} />} accent="amber" />
            </div>
            {Object.keys(scan.exclusions || {}).length > 0 && (
              <details className="scan-exclusion-details">
                <summary>扫描级排除原因与数量（整个目录）</summary>
                <div className="exclusion-list">
                  {Object.entries(scan.exclusions || {}).map(([reason, count]) => (
                    <div key={reason}><span>{reason}</span><b>{formatCount(count)} {scan.exclusion_units?.[reason] || '项'}</b></div>
                  ))}
                </div>
              </details>
            )}
            {scan.players.length ? (
              <PlayerIdentityPicker
                players={scan.players}
                value={props.playerSelection}
                onChange={props.setPlayerSelection}
                disabled={taskRunning || !isSuccess(scan.status)}
              />
            ) : (
              <div className="inline-empty"><AlertCircle size={16} /> 没有发现可分析玩家。请检查目录、谱面匹配与 4K 回放格式。</div>
            )}

            {scanFileTotal > 0 && (
              <>
                <div className="file-list-heading">
                  <div><strong>扫描文件</strong><span>{scanFileTotal.toLocaleString()} 条</span></div>
                  <div className="small-search">
                    <Search size={14} />
                    <input value={fileQuery} onChange={(event) => setFileQuery(event.target.value)} placeholder="筛选文件…" />
                  </div>
                </div>
                <ScanFileList files={scanFiles} scanId={scan?.scan_id} />
                <div className="scan-file-page-controls">
                  <span>{Math.floor(fileOffset / 200) + 1} / {Math.max(1, Math.ceil(scanFileTotal / 200))}{scanFilesBusy ? ' · 读取中' : ''}</span>
                  <button className="button button-quiet button-small" type="button" disabled={!fileOffset || scanFilesBusy} onClick={() => setFileOffset((value) => Math.max(0, value - 200))}><ChevronLeft size={15} />上一页</button>
                  <button className="button button-quiet button-small" type="button" disabled={fileOffset + 200 >= scanFileTotal || scanFilesBusy} onClick={() => setFileOffset((value) => value + 200)}>下一页<ChevronRight size={15} /></button>
                </div>
              </>
            )}
            {legacyFiles.length > 0 && (
              <section className="legacy-confirmations">
                <div className="legacy-confirmation-heading">
                  <strong>旧版 .mr 人工确认</strong>
                  <span>填写玩家名与四个按键码后，上方扫描按钮会变为“重扫确认旧 .mr”；按键码映射到原谱面轨道，Flip 由对齐器另外处理。对账失败仍会排除。</span>
                </div>
                {legacyPageCount > 1 && (
                  <div className="legacy-pagination">
                    <span>第 {legacyPage + 1} / {legacyPageCount} 页 · 每页 {legacyPageSize} 份</span>
                    <button type="button" disabled={legacyPage === 0} onClick={() => setLegacyPage((page) => Math.max(0, page - 1))}>上一页</button>
                    <button type="button" disabled={legacyPage >= legacyPageCount - 1} onClick={() => setLegacyPage((page) => Math.min(legacyPageCount - 1, page + 1))}>下一页</button>
                  </div>
                )}
                {visibleLegacyFiles.map((file) => {
                  const replayPath = file.replay_path || '';
                  const currentFileSha256 = file.legacy_metadata?.file_sha256 || '';
                  const storedForm = props.legacyConfirmations[replayPath];
                  const existing = storedForm?.file_sha256 === currentFileSha256 ? storedForm : undefined;
                  const storedConfirmation = file.legacy_metadata?.confirmation;
                  const storedKeyToLane = objectOf(storedConfirmation?.key_to_lane);
                  const storedKeycodes = ['', '', '', ''];
                  Object.entries(storedKeyToLane).forEach(([keycode, rawLane]) => {
                    const lane = numeric(rawLane);
                    if (lane !== undefined && lane >= 0 && lane < 4) storedKeycodes[lane] = keycode;
                  });
                  const confirmation = existing ?? {
                    file_sha256: currentFileSha256,
                    player_name: typeof storedConfirmation?.player_name === 'string' ? storedConfirmation.player_name : '',
                    user_id: String(storedConfirmation?.user_id ?? ''),
                    keycodes: storedKeycodes as [string, string, string, string],
                    identity_confirmed: storedConfirmation?.identity_confirmed === true,
                    judge_level_c_confirmed: storedConfirmation?.judge_level_c_confirmed === true,
                    pro_judge: false as const,
                    no_custom_judge_confirmed: storedConfirmation?.no_custom_judge_confirmed === true,
                    mods_confirmed: storedConfirmation?.mods_confirmed === true,
                    miss_window_rule: storedConfirmation?.miss_window_rule === 'pre_fix'
                      || storedConfirmation?.miss_window_rule === 'post_fix'
                      ? storedConfirmation.miss_window_rule
                      : '',
                  };
                  const update = (patch: Partial<LegacyConfirmationForm>) => {
                    props.setLegacyConfirmations({
                      ...props.legacyConfirmations,
                      [replayPath]: { ...confirmation, ...patch },
                    });
                  };
                  return (
                    <div className="legacy-confirmation-card" key={replayPath}>
                      <div className="legacy-confirmation-file">
                        <strong title={replayPath}>{file.replay_name || replayPath}</strong>
                        <span>
                          Malody {formatPackedMalodyVersion(file.legacy_metadata?.client_version)}
                          · 模式 {file.legacy_metadata?.mode ?? '未知'}
                          · 判定等级 {file.legacy_metadata?.judge_level ?? '未知'}
                          · Mod {(file.legacy_metadata?.mods ?? []).join('、') || '无'}
                          · Best/Cool/Good/Miss {['best', 'cool', 'good', 'miss'].map((category) => file.legacy_metadata?.judgements?.[category] ?? '—').join('/')}
                          · {file.reason || '待确认'}
                        </span>
                      </div>
                      <div className="legacy-confirmation-fields">
                        <label>
                          <span>玩家名</span>
                          <input value={confirmation.player_name} onChange={(event) => update({ player_name: event.target.value })} />
                        </label>
                        <label>
                          <span>Malody 用户 ID（可选）</span>
                          <input inputMode="numeric" value={confirmation.user_id} onChange={(event) => update({ user_id: event.target.value })} />
                        </label>
                        {confirmation.keycodes.map((keycode, lane) => (
                          <label key={lane}>
                            <span>谱面轨道 {lane + 1} Unity KeyCode</span>
                            <input
                              inputMode="numeric"
                              value={keycode}
                              onChange={(event) => {
                                const next = [...confirmation.keycodes] as [string, string, string, string];
                                next[lane] = event.target.value;
                                update({ keycodes: next });
                              }}
                            />
                          </label>
                        ))}
                      </div>
                      {file.legacy_metadata?.client_version === 0x060320 && (
                        <div className="legacy-miss-window-choice">
                          <strong>6.3.32 Miss 窗口（必选）</strong>
                          <div
                            className="legacy-confirmation-checks"
                            role="radiogroup"
                            aria-label="选择该 6.3.32 回放使用的 Miss 窗口"
                          >
                            <label>
                              <input
                                type="radio"
                                name={`miss-window-${file.legacy_metadata.file_sha256}`}
                                checked={confirmation.miss_window_rule === 'pre_fix'}
                                onChange={() => update({ miss_window_rule: 'pre_fix' })}
                              />
                              早期构建 ±170 ms
                            </label>
                            <label>
                              <input
                                type="radio"
                                name={`miss-window-${file.legacy_metadata.file_sha256}`}
                                checked={confirmation.miss_window_rule === 'post_fix'}
                                onChange={() => update({ miss_window_rule: 'post_fix' })}
                              />
                              修正规则 ±164 ms
                            </label>
                          </div>
                          <small>同为 6.3.32 的构建可能处于规则更新前后；此选项随当前回放 SHA-256 确认保存。</small>
                        </div>
                      )}
                      <div className="legacy-confirmation-checks">
                        <label><input type="checkbox" checked={confirmation.identity_confirmed} onChange={(event) => update({ identity_confirmed: event.target.checked })} />我确认此回放属于所填玩家</label>
                        <label><input type="checkbox" checked={confirmation.judge_level_c_confirmed} onChange={(event) => update({ judge_level_c_confirmed: event.target.checked })} />确认 C 级默认判定</label>
                        <label><input type="checkbox" checked={confirmation.no_custom_judge_confirmed} onChange={(event) => update({ no_custom_judge_confirmed: event.target.checked })} />确认非 Pro 且无自定义判定</label>
                        <label><input type="checkbox" checked={confirmation.mods_confirmed} onChange={(event) => update({ mods_confirmed: event.target.checked })} />确认文件头 Mod 正确且仅为支持组合</label>
                      </div>
                    </div>
                  );
                })}
                <small>轨道映射填写原始 Unity KeyCode 数值（例如 A=97），不是键盘行号。人工声明不会替代自动对账；旧 .mr 没有逐 note 判定记录，含 LN 的谱面及无法唯一重建或计数不符的样本会被拒绝。</small>
              </section>
            )}
            <div className="analyze-action">
              <div><strong>核对身份后开始分析</strong><span>只提交已勾选并确认的 player keys，当前模块、ACC、空档、最短片段与预算参数保持不变。</span></div>
              <button className="button button-primary" type="button" disabled={!props.playerSelection.keys.length || !props.playerSelection.confirmed || taskRunning || !isSuccess(scan.status)} onClick={props.onAnalyze}>
                {props.analysisBusy ? <LoaderCircle className="spin" size={16} /> : <Play size={15} fill="currentColor" />}
                {props.analysisBusy ? '分析中…' : '开始分析'} <ArrowRight size={15} />
              </button>
            </div>
          </div>
        )}
      </div>

      <div className="scan-side-column">
        <div className="surface scope-card">
          <div className="surface-heading compact">
            <div className="section-icon blue"><ShieldCheck size={17} /></div>
            <div><h2>纳入范围</h2><p>当前数据筛选约定</p></div>
          </div>
          <div className="scope-list">
            <ScopeItem label="玩法" value="4K" detail="其他键数不参与" />
            <ScopeItem label="谱面匹配" value="Chart Hash" detail="哈希不符将排除" />
            <ScopeItem label="Mod" value="Flip · Const" detail="处理轨道映射与恒速滚速" />
            <ScopeItem label="回放格式" value=".mrv · .mr" detail="旧 .mr 需手动确认，含 LN 时排除" />
          </div>
          <div className="scope-note"><Info size={14} /> 浏览器不会请求文件选择权限；目录由后端本地读取。</div>
        </div>
        <div className="surface quick-config">
          <div className="surface-heading compact">
            <div className="section-icon amber"><SlidersHorizontal size={17} /></div>
            <div><h2>当前筛选参数</h2><p>分析运行时使用</p></div>
          </div>
          <div className="quick-config-grid">
            <div><span>最低 ACC</span><b>{props.parameterSummary.min_accuracy}%</b></div>
            <div><span>空白切段</span><b>{props.parameterSummary.break_gap_seconds}s</b></div>
            <div><span>最短片段</span><b>{props.parameterSummary.min_segment_seconds}s</b></div>
          </div>
          <button type="button" className="button button-secondary full-width" onClick={props.onOpenModules}>
            调整模块与参数 <ArrowRight size={15} />
          </button>
        </div>
      </div>
    </div>
  );
}

function RecentScans(props: {
  activeScanId?: string;
  busy: boolean;
  onCancel: (scanId: string) => Promise<void>;
  onDelete: (scanId: string) => Promise<void>;
  onResume: (scanId: string) => void;
  refreshOn: boolean;
}) {
  const [data, setData] = useState<ScanHistoryPage | null>(null);
  const [offset, setOffset] = useState(0);
  const [refreshToken, setRefreshToken] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [cancelError, setCancelError] = useState('');
  const [cancelingId, setCancelingId] = useState('');

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError('');
    getScanHistory(20, offset)
      .then((loaded) => active && setData(loaded))
      .catch((loadError) => active && setError(messageOf(loadError)))
      .finally(() => active && setLoading(false));
    return () => {
      active = false;
    };
  }, [offset, refreshToken, props.refreshOn]);

  const hasRunningScans = data?.items.some((item) => !isTerminal(item.status)) ?? false;
  useEffect(() => {
    if (!hasRunningScans) return;
    const timer = window.setTimeout(() => setRefreshToken((token) => token + 1), 2500);
    return () => window.clearTimeout(timer);
  }, [hasRunningScans, refreshToken]);

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.limit)) : 1;
  const currentPage = data ? Math.floor(data.offset / data.limit) : 0;

  async function handleCancel(scanId: string) {
    setCancelError('');
    setCancelingId(scanId);
    try {
      await props.onCancel(scanId);
      setRefreshToken((token) => token + 1);
    } catch (cancelFailure) {
      setCancelError(messageOf(cancelFailure));
    } finally {
      setCancelingId('');
    }
  }

  async function handleDelete(scanId: string) {
    setCancelError('');
    setCancelingId(scanId);
    try {
      await props.onDelete(scanId);
      setRefreshToken((token) => token + 1);
    } catch (deleteFailure) {
      setCancelError(messageOf(deleteFailure));
    } finally {
      setCancelingId('');
    }
  }

  return (
    <section className="surface scan-history-surface">
      <div className="scan-history-heading">
        <div className="surface-heading">
          <div className="section-icon blue"><Clock3 size={17} /></div>
          <div>
            <h2>最近扫描</h2>
            <p>扫描记录保存在本机；分析结果另见“分析历史”。</p>
          </div>
        </div>
        <button
          className="button button-secondary button-small"
          type="button"
          onClick={() => setRefreshToken((token) => token + 1)}
          disabled={loading}
        >
          {loading ? <LoaderCircle className="spin" size={14} /> : <RefreshCw size={14} />}
          刷新
        </button>
      </div>
      {error && <InlineError>{error}</InlineError>}
      {cancelError && <InlineError>{cancelError}</InlineError>}
      {loading && !data && (
        <div className="scan-history-loading"><LoaderCircle className="spin" size={15} /> 正在读取扫描记录…</div>
      )}
      {!loading && !error && data?.total === 0 && (
        <div className="scan-history-empty">还没有扫描记录。</div>
      )}
      {data && data.items.length > 0 && (
        <>
          <div className="scan-history-list">
            {data.items.map((item) => {
              const running = !isTerminal(item.status);
              const isCurrent = item.scan_id === props.activeScanId && props.busy;
              const cancelling = item.status === 'cancelling';
              const cancelled = item.status === 'cancelled' || item.status === 'canceled';
              return (
                <article className="scan-history-item" key={item.scan_id}>
                  <div className="scan-history-item-main">
                    <div className="scan-history-item-heading">
                      <span className={`scan-history-status ${running ? 'running' : cancelled ? 'cancelled' : isFailure(item.status) ? 'failed' : 'complete'}`}>
                        {scanStatusLabel(item.status)}{running ? ` · ${formatProgress(item.progress)}` : ''}
                      </span>
                      <time>{formatScanCreatedAt(item.created_at)}</time>
                    </div>
                    <strong>{item.message || `扫描任务 ${item.scan_id.slice(0, 12)}`}</strong>
                    {!running && (
                      <div className="scan-history-counts">
                        <span>回放 {formatCount(item.replay_count)}</span>
                        <span>匹配 {formatCount(item.matched_count)}</span>
                        <span>可计分 {formatCount(item.eligible_count)}</span>
                      </div>
                    )}
                  </div>
                  <div className="scan-history-actions">
                    {running && item.cancelable && !cancelling && (
                      <button
                        className="button button-quiet button-small scan-history-cancel"
                        type="button"
                        onClick={() => void handleCancel(item.scan_id)}
                        disabled={cancelingId === item.scan_id}
                      >
                        {cancelingId === item.scan_id ? <LoaderCircle className="spin" size={13} /> : <X size={13} />}
                        {cancelingId === item.scan_id ? '正在请求…' : '取消'}
                      </button>
                    )}
                    {running && !item.cancelable && !cancelling && (
                      <span className="scan-history-uncancelable">由其他服务启动，无法单独取消</span>
                    )}
                    {cancelling && <span className="scan-history-uncancelable">正在取消…</span>}
                    <button
                      className="button button-quiet button-small scan-history-open"
                      type="button"
                      onClick={() => props.onResume(item.scan_id)}
                      disabled={props.busy}
                    >
                      {isCurrent ? '正在查看' : running ? '继续查看' : '打开扫描'}
                      <ArrowRight size={13} />
                    </button>
                    {!running && (
                      <button className="button button-quiet button-small task-delete" type="button" title="删除扫描记录" onClick={() => void handleDelete(item.scan_id)} disabled={cancelingId === item.scan_id}>
                        {cancelingId === item.scan_id ? <LoaderCircle className="spin" size={13} /> : <Trash2 size={13} />}删除
                      </button>
                    )}
                  </div>
                </article>
              );
            })}
          </div>
          {data.total > data.limit && (
            <div className="history-pagination scan-history-pagination">
              <span>共 {formatCount(data.total)} 条 · 第 {currentPage + 1} / {totalPages} 页</span>
              <div>
                <button
                  className="button button-quiet button-small"
                  type="button"
                  disabled={currentPage <= 0 || loading}
                  onClick={() => setOffset(Math.max(0, offset - data.limit))}
                >
                  上一页
                </button>
                <button
                  className="button button-quiet button-small"
                  type="button"
                  disabled={currentPage + 1 >= totalPages || loading}
                  onClick={() => setOffset(offset + data.limit)}
                >
                  下一页
                </button>
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}

function ScopeItem({ label, value, detail }: { label: string; value: string; detail: string }) {
  return <div className="scope-item"><span>{label}</span><div><strong>{value}</strong><small>{detail}</small></div><Check size={15} /></div>;
}

function MiniStat({ label, value, icon, accent = 'purple' }: { label: string; value: string; icon: ReactNode; accent?: string }) {
  return <div className="mini-stat"><span className={`mini-stat-icon ${accent}`}>{icon}</span><div><small>{label}</small><strong>{value}</strong></div></div>;
}

function ModuleSettings(props: {
  modules: ModuleDefinition[];
  candidates: ModuleCandidate[];
  trustBusyId: string;
  trustError: string;
  onToggleTrust: (module: ModuleCandidate) => void;
  selection: ModuleSelection;
  setSelection: (value: ModuleSelection) => void;
  moduleParameters: ModuleParameterValues;
  setModuleParameters: (value: ModuleParameterValues) => void;
  fusionMode: 'weighted' | 'recomputed' | 'compare';
  setFusionMode: (value: 'weighted' | 'recomputed' | 'compare') => void;
  parameters: AnalysisParameters;
  setParameters: (value: AnalysisParameters) => void;
  onSaveSettings: () => void;
  settingsSaved: boolean;
  settingsError: string;
  onOpenScan: () => void;
  liveModules: boolean;
}) {
  const grouped = useMemo(() => {
    const output = new Map<string, ModuleDefinition[]>();
    props.modules.forEach((module) => {
      const stage = module.stage;
      output.set(stage, [...(output.get(stage) ?? []), module]);
    });
    return [...output.entries()].sort(([left], [right]) => {
      const leftIndex = MODULE_STAGE_ORDER.indexOf(left);
      const rightIndex = MODULE_STAGE_ORDER.indexOf(right);
      return (leftIndex < 0 ? MODULE_STAGE_ORDER.length : leftIndex)
        - (rightIndex < 0 ? MODULE_STAGE_ORDER.length : rightIndex);
    });
  }, [props.modules]);
  const fusionModules = props.modules.filter((module) => module.stage === 'fusion' || module.stage === 'combine');
  const builtInFusionIds = new Set(['weighted-mean', 'recompute-joined']);
  const selectedCustomFusion = fusionModules.find(
    (module) => module.id === props.selection.fusion && !builtInFusionIds.has(module.id),
  );

  function setParameter<K extends keyof AnalysisParameters>(key: K, value: AnalysisParameters[K]) {
    props.setParameters({ ...props.parameters, [key]: value });
  }

  function setBudget(group: 'sub' | 'parent', key: 'burst' | 'regular' | 'endurance', value: number) {
    props.setParameters({
      ...props.parameters,
      budgets: {
        ...props.parameters.budgets,
        [group]: { ...props.parameters.budgets[group], [key]: value },
      },
    });
  }

  function updateStage(stage: string, id: string) {
    props.setSelection({ ...props.selection, [stage]: id });
  }

  function selectFusion(value: 'weighted' | 'recomputed' | 'compare') {
    const chosen = value === 'recomputed'
      ? fusionModules.find((module) => /拼接|recomput|join/i.test(`${module.name} ${module.id}`))
      : fusionModules.find((module) => /加权|weighted|mean/i.test(`${module.name} ${module.id}`));
    if (chosen) props.setSelection({ ...props.selection, fusion: chosen.id });
    props.setFusionMode(value);
  }

  function selectCustomFusion(module: ModuleDefinition) {
    props.setSelection({ ...props.selection, fusion: module.id });
    props.setFusionMode('weighted');
  }

  function setCustomModuleParameter(moduleId: string, parameterName: string, value: unknown) {
    const moduleValues = props.moduleParameters[moduleId] ?? {};
    props.setModuleParameters({
      ...props.moduleParameters,
      [moduleId]: { ...moduleValues, [parameterName]: value },
    });
  }

  function renderCustomParameters(module: ModuleDefinition) {
    if (!module.trusted || !module.parameters || Array.isArray(module.parameters)) return null;
    const values = props.moduleParameters[module.id] ?? {};
    const schema = module.parameters;
    const entries = Object.entries(schema);
    if (!entries.length) return null;
    return (
      <div className="module-parameter-list">
        {entries.map(([name, rawDefinition]) => {
          const definition = (
            typeof rawDefinition === 'string'
              ? { default: rawDefinition }
              : objectOf(rawDefinition)
          ) as ModuleParameterDefinition;
          const value = values[name] ?? definition.default ?? '';
          const type = String(definition.type || 'string');
          if (type === 'choice' && Array.isArray(definition.values)) {
            const options = definition.values;
            const selectedIndex = options.findIndex((option) => Object.is(option, value));
            return (
              <label className="module-parameter-field" key={name}>
                <span>{name}</span>
                <select
                  value={selectedIndex < 0 ? '' : String(selectedIndex)}
                  onChange={(event) => {
                    const optionIndex = Number(event.currentTarget.value);
                    if (Number.isInteger(optionIndex) && optionIndex >= 0 && optionIndex < options.length) {
                      setCustomModuleParameter(module.id, name, options[optionIndex]);
                    }
                  }}
                >
                  {selectedIndex < 0 && <option value="" disabled>请选择</option>}
                  {options.map((option, index) => <option key={`${index}-${String(option)}`} value={String(index)}>{String(option)}</option>)}
                </select>
              </label>
            );
          }
          if (type === 'boolean') {
            return (
              <label className="module-parameter-field" key={name}>
                <span>{name}</span>
                <input
                  type="checkbox"
                  checked={value === true}
                  onChange={(event) => setCustomModuleParameter(module.id, name, event.target.checked)}
                />
              </label>
            );
          }
          return (
            <label className="module-parameter-field" key={name}>
              <span>{name}</span>
              <input
                type={type === 'number' || type === 'integer' ? 'number' : 'text'}
                min={typeof definition.min === 'number' ? definition.min : undefined}
                max={typeof definition.max === 'number' ? definition.max : undefined}
                maxLength={type === 'string' && typeof definition.max_length === 'number' ? definition.max_length : undefined}
                step={type === 'integer' ? 1 : 'any'}
                value={String(value)}
                onChange={(event) => setCustomModuleParameter(
                  module.id,
                  name,
                  type === 'number' ? Number(event.target.value) : type === 'integer' ? Math.trunc(Number(event.target.value)) : event.target.value,
                )}
              />
            </label>
          );
        })}
      </div>
    );
  }
  const selectedCustomFusionParameters = selectedCustomFusion
    ? renderCustomParameters(selectedCustomFusion)
    : null;

  return (
    <div className="settings-layout">
      <div className="settings-main">
        {props.candidates.length > 0 && (
          <section className="surface module-section module-trust-section">
            <div className="module-section-title">
              <div>
                <h2>本地扩展模块</h2>
                <p>模块目录中的代码默认不会运行。审阅来源后，明确点击信任才可加载。</p>
              </div>
              <span className="module-source">{props.candidates.length} 个候选</span>
            </div>
            <div className="module-candidate-list">
              {props.candidates.map((candidate) => (
                <div className="module-candidate" key={candidate.id}>
                  <div className="module-candidate-copy">
                    <strong>{candidate.name}</strong>
                    <span>{candidate.id} · {moduleStageLabel(candidate.stage)} · {candidate.version || '未标注版本'}{candidate.entrypoint ? ` · ${candidate.entrypoint}` : ''}</span>
                    <small className="module-contract">{moduleIoLabel(candidate)}</small>
                    {candidate.source_sha256 && <small className="module-fingerprint">源码 SHA-256 · {candidate.source_sha256.slice(0, 20)}…</small>}
                    <small>{candidate.load_error || candidate.description || '本地模块尚未提供说明。'}</small>
                  </div>
                  <button
                    className={`button ${candidate.trusted ? 'button-quiet' : 'button-primary'} button-small`}
                    disabled={!candidate.loadable || props.trustBusyId === candidate.id}
                    onClick={() => props.onToggleTrust(candidate)}
                    type="button"
                  >
                    {props.trustBusyId === candidate.id
                      ? '处理中…'
                      : candidate.trusted ? '撤销信任' : '信任并启用'}
                  </button>
                </div>
              ))}
            </div>
            {props.trustError && <InlineError>{props.trustError}</InlineError>}
          </section>
        )}
        <section className="surface module-section">
          <div className="module-section-title">
            <div>
              <h2>选择分析模块</h2>
              <p>选择回放解析、谱面解析、对齐、分类、难度与 RC/LN ACC 阶段模块；融合模式单独设置。</p>
            </div>
            <span className={`module-source ${props.liveModules ? 'live' : ''}`}>
              <span />{props.liveModules ? '后端模块目录' : '预览模块'}
            </span>
          </div>
          {grouped.filter(([stage]) => CONFIGURABLE_MODULE_STAGES.has(stage)).map(([stage, entries]) => (
            <div className="module-group" key={stage}>
              <div className="module-group-label">{moduleStageLabel(stage)}<span>{entries.length} 个可用模块</span></div>
              <div className="module-options">
                {entries.map((module) => (
                  <div className="module-option-wrap" key={module.id}>
                    <button
                      className={`module-option ${props.selection[stage] === module.id ? 'selected' : ''}`}
                      onClick={() => updateStage(stage, module.id)}
                      type="button"
                    >
                      <span className="module-radio">{props.selection[stage] === module.id && <span />}</span>
                      <span className="module-option-copy">
                        <strong>{module.name}</strong>
                        <small>{module.description || `${module.language || '算法模块'} · ${module.version || '未标注版本'}`}</small>
                        <small className="module-contract">{moduleIoLabel(module)}</small>
                      </span>
                      <span className="module-version">{module.version || module.language || '默认'}</span>
                    </button>
                    {module.trusted && props.selection[stage] === module.id && renderCustomParameters(module)}
                  </div>
                ))}
              </div>
            </div>
          ))}
          <div className="module-group fusion-group">
            <div className="module-group-label">融合模式<span>支持并列运行与比较</span></div>
            {(props.fusionMode === 'weighted' || props.fusionMode === 'compare') && (
              <ControlGroup label="片段加权依据">
                <ChoiceButton active={props.parameters.weight_by === 'duration'} onClick={() => setParameter('weight_by', 'duration')}>按时长加权</ChoiceButton>
                <ChoiceButton active={props.parameters.weight_by === 'notes'} onClick={() => setParameter('weight_by', 'notes')}>按可评分 note 加权</ChoiceButton>
              </ControlGroup>
            )}
            <div className="fusion-choice-grid">
              <FusionChoice
                active={props.fusionMode === 'weighted'}
                title="片段级加权"
                detail={`片段值采用 ACC=95% 时等于难度的标定公式，再按${props.parameters.weight_by === 'notes' ? '可评分 note 数' : '片段时长'}加权。`}
                onClick={() => selectFusion('weighted')}
              />
              <FusionChoice
                active={props.fusionMode === 'recomputed'}
                title="拼接后重算"
                detail="保留时间结构，拼接选中片段后重算难度与 ACC，并按 ACC=95% 锚点融合。"
                onClick={() => selectFusion('recomputed')}
              />
              <FusionChoice
                active={props.fusionMode === 'compare'}
                title="并列比较"
                detail="两种口径都运行，结果中可直接对照。"
                onClick={() => selectFusion('compare')}
              />
            </div>
            {fusionModules.length > 0 && (
              <div className="fusion-module-list">
                {fusionModules.map((module) => {
                  const builtIn = builtInFusionIds.has(module.id);
                  return (
                    <div className="fusion-module-entry" key={module.id}>
                      <span className="tiny-check"><Check size={11} /></span><b>{module.name}</b><small>{module.version || 'module'}</small>
                      {!builtIn && (
                        <button
                          className={`button button-small ${props.selection.fusion === module.id ? 'button-primary' : 'button-quiet'}`}
                          onClick={() => selectCustomFusion(module)}
                          type="button"
                        >
                          {props.selection.fusion === module.id ? '当前方案' : '选用模块'}
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
            {selectedCustomFusion && selectedCustomFusionParameters && (
              <div className="fusion-module-parameters">
                <div className="module-group-label">当前融合模块参数<span>{selectedCustomFusion.name}</span></div>
                {selectedCustomFusionParameters}
              </div>
            )}
          </div>
        </section>

        <section className="surface parameters-section">
          <div className="surface-heading">
            <div className="section-icon amber"><SlidersHorizontal size={18} /></div>
            <div><h2>筛选与片段参数</h2><p>ACC 门槛按每个判定窗口分别应用。</p></div>
          </div>
          <div className="parameter-grid">
            <NumberField label="最低有效 ACC" suffix="%" min={0} max={100} step={1} value={props.parameters.min_accuracy} onChange={(value) => setParameter('min_accuracy', value)} help="低于此值的片段不参与估计。" />
            <NumberField label="空白切段阈值" suffix="秒" min={0.1} max={30} step={0.1} value={props.parameters.break_gap_seconds} onChange={(value) => setParameter('break_gap_seconds', value)} help="连续无 note 时超过阈值则截断。" />
            <NumberField label="最短片段长度" suffix="秒" min={0} max={60} step={0.5} value={props.parameters.min_segment_seconds} onChange={(value) => setParameter('min_segment_seconds', value)} help="短于该长度的片段将丢弃。" />
            <NumberField label="爆发片段上限" suffix="秒" min={0.1} max={120} step={0.5} value={props.parameters.burst_max_seconds} onChange={(value) => setParameter('burst_max_seconds', value)} help="不超过该上限的有效片段归为爆发。" />
            <NumberField label="常规片段上限" suffix="秒" min={1} max={600} step={1} value={props.parameters.regular_max_seconds} onChange={(value) => setParameter('regular_max_seconds', value)} help="长于该上限的片段同时计入耐力。" />
            <details className="difficulty-advanced"><summary>Fixed Density · LN 难度高级参数</summary>
            <ControlGroup label="LN 难度 OD">
              <ChoiceButton active={props.parameters.difficulty_od === null} onClick={() => setParameter('difficulty_od', null)}>使用谱面 OD</ChoiceButton>
              <ChoiceButton active={props.parameters.difficulty_od !== null} onClick={() => setParameter('difficulty_od', 8)}>固定覆盖</ChoiceButton>
              {props.parameters.difficulty_od !== null && (
                <NumberField label="覆盖 OD" suffix="OD" min={0} max={10} step={0.1} value={props.parameters.difficulty_od} onChange={(value) => setParameter('difficulty_od', value)} />
              )}
            </ControlGroup>
            <ControlGroup label="拼接重算 OD 聚合">
              <ChoiceButton active={props.parameters.joined_od_weight_by === 'notes'} onClick={() => setParameter('joined_od_weight_by', 'notes')}>按可评分 note 数</ChoiceButton>
              <ChoiceButton active={props.parameters.joined_od_weight_by === 'duration'} onClick={() => setParameter('joined_od_weight_by', 'duration')}>按片段时长</ChoiceButton>
            </ControlGroup>
            </details>
          </div>
          <div className="budget-title"><Activity size={16} /><strong>ACC 判定窗口</strong></div>
          <div className="control-groups parameter-window-choices">
            {[50, 100, 200].map((windowMs) => (
              <ChoiceButton
                key={windowMs}
                active={props.parameters.miss_windows_ms.includes(windowMs as 50 | 100 | 200)}
                onClick={() => {
                  const current = props.parameters.miss_windows_ms;
                  const value = windowMs as 50 | 100 | 200;
                  if (current.includes(value) && current.length === 1) return;
                  setParameter(
                    'miss_windows_ms',
                    current.includes(value) ? current.filter((item) => item !== value) : [...current, value].sort((left, right) => left - right),
                  );
                }}
              >
                {windowMs}ms · {ACCURACY_WINDOW_NAMES[windowMs]}
              </ChoiceButton>
            ))}
          </div>
          <div className="budget-title"><Clock3 size={16} /><strong>难度曝光时长预算</strong><span>秒 · 最后一个片段不切开，可略超目标</span></div>
          <div className="budget-table-wrap">
            <table className="budget-table">
              <thead><tr><th>统计范围</th><th>爆发</th><th>常规</th><th>耐力</th></tr></thead>
              <tbody>
                {(['sub', 'parent'] as const).map((group) => (
                  <tr key={group}>
                    <th>{group === 'sub' ? '小类' : '大类 / 总值'}</th>
                    {(['burst', 'regular', 'endurance'] as const).map((period) => (
                      <td key={period}>
                        <input
                          aria-label={`${group === 'sub' ? '小类' : '大类'}${DURATION_NAMES[period]}预算秒数`}
                          type="number"
                          min={0}
                          step={10}
                          value={props.parameters.budgets[group][period]}
                          onChange={(event) => setBudget(group, period, Number(event.target.value))}
                        />
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="parameter-footnote"><Info size={14} /> 片段保留内部顺序与头尾空白；标签之间允许重叠。</div>
        </section>
      </div>

      <aside className="settings-side">
        <div className="surface method-card">
          <div className="method-card-mark"><Sparkles size={18} /></div>
          <h3>方法摘要</h3>
          <p>当前面板估计的是玩家对高难度有效片段的表现，不等同于普适潜在能力。</p>
          <div className="method-divider" />
          <ul>
            <li><Check size={14} /> 4K，谱面哈希匹配</li>
            <li><Check size={14} /> ACC 门槛独立于 50 / 100 / 200ms</li>
            <li><Check size={14} /> 小写 baka 二次曲线</li>
            <li><Check size={14} /> LN 使用 baka-e 纳入尾判</li>
            <li><Check size={14} /> 初版不做重采样</li>
          </ul>
        </div>
        <div className="surface cache-card">
          <div className="cache-heading"><Database size={16} /><strong>分阶段缓存</strong></div>
          <p>切换融合模块不会重解析回放。片段分值以 ACC=95% 为难度锚点；模块版本、参数与输入变化会使相关阶段缓存失效。</p>
          <div className="cache-pipeline"><span>解析</span><i /><span>对齐</span><i /><span>片段</span><i /><span>融合</span></div>
        </div>
        {props.settingsError && <InlineError>{props.settingsError}</InlineError>}
        <button className="button button-quiet full-width" onClick={props.onSaveSettings} type="button">
          {props.settingsSaved ? <Check size={15} /> : <Settings2 size={15} />}
          {props.settingsSaved ? '设置已保存' : '保存全部设置'}
        </button>
        <button className="button button-primary full-width" onClick={props.onOpenScan} type="button">
          <ScanSearch size={16} /> 前往目录扫描 <ArrowRight size={15} />
        </button>
      </aside>
    </div>
  );
}

function FusionChoice({ active, title, detail, onClick }: { active: boolean; title: string; detail: string; onClick: () => void }) {
  return (
    <button className={`fusion-choice ${active ? 'active' : ''}`} onClick={onClick} type="button">
      <span className="fusion-choice-top"><span className="module-radio">{active && <span />}</span><strong>{title}</strong></span>
      <small>{detail}</small>
    </button>
  );
}

function NumberField(props: {
  label: string;
  suffix: string;
  min: number;
  max: number;
  step: number;
  value: number;
  help?: string;
  onChange: (value: number) => void;
}) {
  return (
    <label className="number-field">
      <span className="number-field-label">{props.label}</span>
      <span className="number-input-wrap">
        <input
          aria-label={props.label}
          type="number"
          min={props.min}
          max={props.max}
          step={props.step}
          value={props.value}
          onChange={(event) => props.onChange(Number(event.target.value))}
        />
        <span>{props.suffix}</span>
      </span>
      {props.help && <small>{props.help}</small>}
    </label>
  );
}

function scanStatusLabel(status: string): string {
  if (status === 'cancelling') return '正在取消';
  if (status === 'cancelled' || status === 'canceled') return '已取消';
  if (isFailure(status)) return '失败';
  if (isSuccess(status)) return '已完成';
  return '进行中';
}

function messageOf(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : '发生未知错误。';
}

function pause(milliseconds: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, milliseconds));
}

export default App;
