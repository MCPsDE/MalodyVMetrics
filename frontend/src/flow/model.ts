import type { JsonRecord, SegmentLifecycleNode } from '../types';

export const STAGES: Record<string, string> = {
  input_filter: '输入筛选', enumeration: '目录枚举', chart_parse: '谱面解析',
  replay_parse: '回放解析', matching: '哈希匹配', players: '玩家索引',
  replay_source: '原始回放', chart_source: '原始谱面', chart_transform: 'Mod · 倍速变换',
  alignment: '音符与打击对齐', classification: '模式识别', labels: '标签时间区间',
  sparse_excerpt: '稀疏节选', segmentation: '空白切段', segment: '当前片段',
  difficulty: 'RC / LN 难度', accuracy: '逐打击 ACC', selection: '难度排序 · 预算截断',
  fusion: '分值聚合', dimension_score: '能力贡献', complete: '完成',
};

export function record(value: unknown): JsonRecord {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as JsonRecord : {};
}

export function rows(value: unknown): JsonRecord[] {
  return Array.isArray(value) ? value.map(record) : [];
}

export function number(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) ? value : undefined;
}

export function formatted(value: unknown, digits = 2): string {
  const numeric = number(value);
  return numeric === undefined ? '—' : numeric.toLocaleString('zh-CN', { maximumFractionDigits: digits });
}

export function label(stage: string): string {
  return STAGES[stage] ?? stage;
}

export function nodeData(nodes: SegmentLifecycleNode[], stage: string): JsonRecord {
  return record(nodes.find((node) => node.stage === stage)?.data);
}

export const FIELD_NAMES: Record<string, string> = {
  processed: '已处理', rejected: '已排除', total: '总数', cached: '缓存复用',
  note_count: '音符', tap_count: '单键', hold_count: '长按', observation_count: '观测',
  matched_count: '匹配', unmatched_count: '未命中', unscorable_count: '不可评分',
  record_count: '回放记录', frame_count: '输入帧', key_count: '轨道',
  interval_count: '区间', merged_interval_count: '合并后区间', covered_seconds: '标签覆盖秒数',
  retained_note_count: '保留音符', removed_note_count: '删除音符', source_note_count: '原始音符',
  fragment_count: '片段', rejected_short_count: '短片段丢弃', dimension_count: '维度',
  break_gap_seconds: '空白切分 / s', minimum_seconds: '最短片段 / s',
  burst_max_seconds: '爆发上界 / s', regular_max_seconds: '常规上界 / s',
  playback_rate: '播放倍率', overall_difficulty: 'OD', used_value: '使用难度',
  rc_value: 'RC 难度', ln_value: 'LN 难度', difficulty: '难度', accuracy: 'ACC / %',
  score: '片段表现', duration_seconds: '有效时长 / s', timeline_duration_seconds: '时间跨度 / s',
  start_ms: '开始 / ms', end_ms: '结束 / ms', window_ms: 'Miss 窗口 / ms',
  min: '最小偏差', max: '最大偏差', mean: '平均偏差', mean_absolute: '平均绝对偏差',
  early_count: '提前', late_count: '滞后', miss_window_ms: 'Miss 窗口 / ms',
  value_percent: 'ACC / %', value_fraction: 'ACC', count: '数量',
};

export function numericalMetrics(data: JsonRecord): [string, number][] {
  return Object.entries(data).flatMap(([key, value]) => {
    if (typeof value === 'number' && Number.isFinite(value)) return [[FIELD_NAMES[key] ?? key, value] as [string, number]];
    if (['notes', 'head_observations', 'hold_tail_observations', 'retained', 'source', 'observation_summary'].includes(key)) {
      return Object.entries(record(value)).flatMap(([nested, numeric]) =>
        typeof numeric === 'number' && Number.isFinite(numeric)
          ? [[`${key === 'hold_tail_observations' ? '尾判 · ' : ''}${FIELD_NAMES[nested] ?? nested}`, numeric] as [string, number]]
          : [],
      );
    }
    return [];
  });
}
