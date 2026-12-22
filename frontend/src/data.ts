import type { AnalysisParameters, DimensionRecord, ModuleDefinition, SegmentRecord } from './types';

export const DEFAULT_SETTINGS = {
  replay_dir: '',
  chart_dir: '',
};

export const DEFAULT_PARAMETERS: AnalysisParameters = {
  min_accuracy: 90,
  break_gap_seconds: 2,
  min_segment_seconds: 5,
  difficulty_od: null,
  burst_max_seconds: 10,
  regular_max_seconds: 30,
  miss_windows_ms: [50, 100, 200],
  weight_by: 'duration',
  joined_od_weight_by: 'notes',
  budgets: {
    sub: { burst: 100, regular: 500, endurance: 500 },
    parent: { burst: 500, regular: 1000, endurance: 1000 },
  },
};

export const STAGE_LABELS: Record<string, string> = {
  parser: '回放解析',
  replay_parser: '回放解析',
  chart_parser: '谱面解析',
  segmenter: '片段切分',
  selector: '难度筛选与截断',
  classifier: '分类器',
  tagger: '分类器',
  difficulty: '难度算法',
  rc_ln: '难度算法',
  accuracy: 'ACC 算法',
  rc_accuracy: 'RC ACC 算法',
  ln_accuracy: 'LN ACC 算法',
  acc: 'ACC 算法',
  fusion: '融合算法',
  combine: '融合算法',
};

export const SAMPLE_DIMENSIONS: DimensionRecord[] = [
  { id: 'rc-total', label: 'RC 总值', level: 'total', scope: 'RC', score: 8.42, values: { burst: { 50: { weighted: 8.42, recomputed: 8.36 }, 100: { weighted: 8.65, recomputed: 8.57 }, 200: { weighted: 9.02, recomputed: 8.91 } }, regular: { 50: { weighted: 7.82, recomputed: 7.76 }, 100: { weighted: 8.11, recomputed: 8.05 }, 200: { weighted: 8.49, recomputed: 8.38 } }, endurance: { 50: { weighted: 7.35, recomputed: 7.28 }, 100: { weighted: 7.72, recomputed: 7.63 }, 200: { weighted: 8.03, recomputed: 7.94 } } }, coverage: 0.94, effective_seconds: 940, target_seconds: 1000, segment_count: 48, replay_count: 19, chart_count: 16 },
  { id: 'ln-total', label: 'LN 总值', level: 'total', scope: 'LN', score: 7.76, values: { burst: { 50: { weighted: 7.76, recomputed: 7.69 }, 100: { weighted: 8.03, recomputed: 7.96 }, 200: { weighted: 8.37, recomputed: 8.28 } }, regular: { 50: { weighted: 7.13, recomputed: 7.07 }, 100: { weighted: 7.48, recomputed: 7.4 }, 200: { weighted: 7.91, recomputed: 7.81 } }, endurance: { 50: { weighted: 6.82, recomputed: 6.75 }, 100: { weighted: 7.19, recomputed: 7.09 }, 200: { weighted: 7.61, recomputed: 7.5 } } }, coverage: 0.83, effective_seconds: 830, target_seconds: 1000, segment_count: 36, replay_count: 17, chart_count: 15 },
  { id: 'rc-stream', label: 'Stream', level: 'major', scope: 'RC', score: 8.81, parent_id: 'rc-total', values: { burst: { 50: { weighted: 8.81, recomputed: 8.74 }, 100: { weighted: 9.05, recomputed: 8.96 }, 200: { weighted: 9.42, recomputed: 9.31 } }, regular: { 50: { weighted: 8.15, recomputed: 8.08 }, 100: { weighted: 8.47, recomputed: 8.38 }, 200: { weighted: 8.88, recomputed: 8.76 } }, endurance: { 50: { weighted: 7.67, recomputed: 7.59 }, 100: { weighted: 8.01, recomputed: 7.91 }, 200: { weighted: 8.34, recomputed: 8.22 } } }, coverage: 1.08, effective_seconds: 1080, target_seconds: 1000, segment_count: 22, replay_count: 16, chart_count: 14 },
  { id: 'rc-chord', label: 'Chordstream', level: 'major', scope: 'RC', score: 7.92, parent_id: 'rc-total', values: { burst: { 50: { weighted: 7.92, recomputed: 7.86 }, 100: { weighted: 8.14, recomputed: 8.07 }, 200: { weighted: 8.49, recomputed: 8.39 } }, regular: { 50: { weighted: 7.35, recomputed: 7.28 }, 100: { weighted: 7.67, recomputed: 7.59 }, 200: { weighted: 7.98, recomputed: 7.89 } }, endurance: { 50: { weighted: 6.98, recomputed: 6.91 }, 100: { weighted: 7.27, recomputed: 7.19 }, 200: { weighted: 7.58, recomputed: 7.49 } } }, coverage: 0.72, effective_seconds: 720, target_seconds: 1000, segment_count: 14, replay_count: 12, chart_count: 11 },
  { id: 'rc-jacks', label: 'Jacks', level: 'major', scope: 'RC', score: 7.41, parent_id: 'rc-total', values: { burst: { 50: { weighted: 7.41, recomputed: 7.33 }, 100: { weighted: 7.68, recomputed: 7.59 }, 200: { weighted: 8.02, recomputed: 7.91 } }, regular: { 50: { weighted: 6.88, recomputed: 6.81 }, 100: { weighted: 7.16, recomputed: 7.07 }, 200: { weighted: 7.49, recomputed: 7.39 } }, endurance: { 50: { weighted: 6.49, recomputed: 6.42 }, 100: { weighted: 6.82, recomputed: 6.73 }, 200: { weighted: 7.12, recomputed: 7.02 } } }, coverage: 0.62, effective_seconds: 620, target_seconds: 1000, segment_count: 12, replay_count: 11, chart_count: 10 },
  { id: 'ln-coordination', label: 'Coordination', level: 'major', scope: 'LN', score: 8.12, parent_id: 'ln-total', values: { burst: { 50: { weighted: 8.12, recomputed: 8.04 }, 100: { weighted: 8.41, recomputed: 8.31 }, 200: { weighted: 8.79, recomputed: 8.67 } }, regular: { 50: { weighted: 7.61, recomputed: 7.52 }, 100: { weighted: 7.98, recomputed: 7.87 }, 200: { weighted: 8.32, recomputed: 8.2 } }, endurance: { 50: { weighted: 7.13, recomputed: 7.05 }, 100: { weighted: 7.47, recomputed: 7.37 }, 200: { weighted: 7.81, recomputed: 7.7 } } }, coverage: 0.91, effective_seconds: 910, target_seconds: 1000, segment_count: 16, replay_count: 14, chart_count: 13 },
  { id: 'ln-density', label: 'Density', level: 'major', scope: 'LN', score: 7.57, parent_id: 'ln-total', values: { burst: { 50: { weighted: 7.57, recomputed: 7.5 }, 100: { weighted: 7.86, recomputed: 7.77 }, 200: { weighted: 8.19, recomputed: 8.08 } }, regular: { 50: { weighted: 7.02, recomputed: 6.94 }, 100: { weighted: 7.31, recomputed: 7.22 }, 200: { weighted: 7.65, recomputed: 7.54 } }, endurance: { 50: { weighted: 6.7, recomputed: 6.62 }, 100: { weighted: 6.99, recomputed: 6.9 }, 200: { weighted: 7.3, recomputed: 7.2 } } }, coverage: 0.68, effective_seconds: 680, target_seconds: 1000, segment_count: 11, replay_count: 10, chart_count: 9 },
  { id: 'ln-wildcard', label: 'Wildcard', level: 'major', scope: 'LN', score: 7.18, parent_id: 'ln-total', values: { burst: { 50: { weighted: 7.18, recomputed: 7.1 }, 100: { weighted: 7.45, recomputed: 7.36 }, 200: { weighted: 7.78, recomputed: 7.67 } }, regular: { 50: { weighted: 6.72, recomputed: 6.64 }, 100: { weighted: 7.02, recomputed: 6.93 }, 200: { weighted: 7.34, recomputed: 7.23 } }, endurance: { 50: { weighted: 6.4, recomputed: 6.32 }, 100: { weighted: 6.69, recomputed: 6.59 }, 200: { weighted: 7.01, recomputed: 6.9 } } }, coverage: 0.54, effective_seconds: 540, target_seconds: 1000, segment_count: 9, replay_count: 8, chart_count: 7 },
  { id: 'rc-stream-sub', label: 'Stream · 密集交替', level: 'sub', scope: 'RC', parent_id: 'rc-stream', score: 9.12, values: { burst: { 50: { weighted: 9.12, recomputed: 9.04 }, 100: { weighted: 9.37, recomputed: 9.27 }, 200: { weighted: 9.73, recomputed: 9.61 } }, regular: { 50: { weighted: 8.34, recomputed: 8.26 }, 100: { weighted: 8.66, recomputed: 8.56 }, 200: { weighted: 9.05, recomputed: 8.93 } }, endurance: { 50: { weighted: 7.87, recomputed: 7.78 }, 100: { weighted: 8.21, recomputed: 8.1 }, 200: { weighted: 8.56, recomputed: 8.43 } } }, coverage: 0.98, effective_seconds: 98, target_seconds: 100, segment_count: 8, replay_count: 7, chart_count: 6 },
  { id: 'rc-chord-sub', label: 'Chordstream · 同押跨度', level: 'sub', scope: 'RC', parent_id: 'rc-chord', score: 8.28, values: { burst: { 50: { weighted: 8.28, recomputed: 8.19 }, 100: { weighted: 8.53, recomputed: 8.43 }, 200: { weighted: 8.89, recomputed: 8.77 } }, regular: { 50: { weighted: 7.67, recomputed: 7.58 }, 100: { weighted: 8.02, recomputed: 7.91 }, 200: { weighted: 8.36, recomputed: 8.24 } }, endurance: { 50: { weighted: 7.24, recomputed: 7.15 }, 100: { weighted: 7.59, recomputed: 7.48 }, 200: { weighted: 7.91, recomputed: 7.79 } } }, coverage: 0.44, effective_seconds: 44, target_seconds: 100, segment_count: 4, replay_count: 3, chart_count: 3 },
  { id: 'ln-density-sub', label: 'Density · 连续长押', level: 'sub', scope: 'LN', parent_id: 'ln-density', score: 7.96, values: { burst: { 50: { weighted: 7.96, recomputed: 7.88 }, 100: { weighted: 8.23, recomputed: 8.13 }, 200: { weighted: 8.59, recomputed: 8.47 } }, regular: { 50: { weighted: 7.32, recomputed: 7.23 }, 100: { weighted: 7.66, recomputed: 7.55 }, 200: { weighted: 8.02, recomputed: 7.9 } }, endurance: { 50: { weighted: 7.01, recomputed: 6.92 }, 100: { weighted: 7.35, recomputed: 7.23 }, 200: { weighted: 7.68, recomputed: 7.55 } } }, coverage: 0.76, effective_seconds: 76, target_seconds: 100, segment_count: 6, replay_count: 5, chart_count: 5 },
  { id: 'ln-coordination-sub', label: 'Coordination · 双手交错', level: 'sub', scope: 'LN', parent_id: 'ln-coordination', score: 8.66, values: { burst: { 50: { weighted: 8.66, recomputed: 8.57 }, 100: { weighted: 8.96, recomputed: 8.85 }, 200: { weighted: 9.34, recomputed: 9.21 } }, regular: { 50: { weighted: 8.12, recomputed: 8.02 }, 100: { weighted: 8.48, recomputed: 8.37 }, 200: { weighted: 8.84, recomputed: 8.71 } }, endurance: { 50: { weighted: 7.63, recomputed: 7.54 }, 100: { weighted: 7.98, recomputed: 7.86 }, 200: { weighted: 8.31, recomputed: 8.18 } } }, coverage: 0.89, effective_seconds: 89, target_seconds: 100, segment_count: 7, replay_count: 6, chart_count: 6 },
];

const replayNames = ['mystic road.mrv', 'blue hour.mrv', 'orbit line.mrv', 'echoes.mrv', 'night train.mrv'];
const chartNames = ['Blue Archive - Unwelcome School', 'Starlight', 'Night Sky', 'Luminous'];
const categories = ['Stream', 'Chordstream', 'Jacks', 'Coordination', 'Density', 'Wildcard'];

export const SAMPLE_SEGMENTS: SegmentRecord[] = Array.from({ length: 42 }, (_, index) => {
  const category = categories[index % categories.length];
  const scope = ['Coordination', 'Density', 'Wildcard'].includes(category) ? 'LN' : 'RC';
  const dimensionId = `${scope.toLowerCase()}-${category.toLowerCase()}`;
  const difficulty = 5.4 + ((index * 17) % 41) / 10;
  const accuracy = Math.min(99.8, 90.2 + ((index * 13) % 92) / 10);
  return {
    id: `sample-${index}`,
    category,
    dimension_id: dimensionId,
    parent_id: `${scope.toLowerCase()}-total`,
    dimension_level: 'major',
    scope,
    duration_seconds: 8 + ((index * 23) % 86),
    difficulty,
    accuracy,
    score: difficulty + Math.abs(difficulty) * ((accuracy / 100) / 0.95 - 1),
    window_ms: ([50, 100, 200] as const)[index % 3],
    fusion: index % 2 === 0 ? 'weighted' : 'recomputed',
    replay_name: replayNames[index % replayNames.length],
    chart_name: chartNames[index % chartNames.length],
  };
});

export const SAMPLE_EXCLUSIONS: Record<string, number> = {
  'ACC 低于 90%': 21,
  '连续空白超过 2 秒': 8,
  '未找到匹配谱面': 3,
};

export const SAMPLE_MODULES: ModuleDefinition[] = [
  { id: 'note-gap-segmenter', name: '空白区间切段器', stage: 'segmenter', version: '1.0.0', description: '按无 note 空档分段并保留片段内部时间结构。', language: 'Python' },
  { id: 'difficulty-rank-truncate', name: '难度排序预算截断', stage: 'selector', version: '1.0.0', description: 'ACC 过滤后按难度预算选择完整片段。', language: 'Python' },
  { id: 'rework-pattern', name: '4K 原始区间分类器', stage: 'classifier', version: 'external-source', description: '提取未聚类、未裁剪的标签区间。', language: 'JavaScript' },
  { id: 'fixed-density', name: 'Fixed Density · RC/LN', stage: 'difficulty', version: 'Nick2357111', description: '计算连续 RC 与 LN 难度值。', language: 'JavaScript' },
  { id: 'baka-lower', name: '小写 baka 二次曲线', stage: 'rc_accuracy', version: '1.0.0', description: '按重建 delta 计算 RC ACC。', language: 'Python' },
  { id: 'baka-e-lower', name: '小写 baka-e 二次曲线', stage: 'ln_accuracy', version: '1.0.0', description: '按重建 delta 计算 LN ACC，并计入尾判。', language: 'Python' },
  { id: 'weighted-mean', name: '片段加权均值', stage: 'fusion', version: '1.1.0', description: '逐片段按 ACC=95% 锚点融合（D + |D|×(ACC/95%-1)），再按时长加权。', language: 'Python' },
  { id: 'recompute-joined', name: '拼接后重算', stage: 'fusion', version: '1.1.0', description: '保留选中片段结构，拼接后重算难度与 ACC，并按 ACC=95% 锚点融合。', language: 'Python' },
];
