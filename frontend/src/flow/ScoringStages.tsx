import type { JsonRecord } from '../types';
import { formatted, number, record, rows } from './model';
import BudgetRanking from './BudgetRanking';
import JoinedAssembly from './JoinedAssembly';

const BUCKETS: Record<string, string> = { burst: '爆发', regular: '常规', endurance: '耐力' };

const SELECTION_REASONS: Record<string, string> = {
  budget_exhausted: '预算已满',
  low_accuracy: 'ACC 低于门槛',
  accuracy_unavailable: 'ACC 不可用',
};

function fraction(value: unknown): number | undefined {
  const parsed = number(value);
  if (parsed === undefined) return undefined;
  return parsed > 1 ? parsed / 100 : parsed;
}

function ScoreDerivation({ difficulty, accuracy, score }: { difficulty: unknown; accuracy: unknown; score: unknown }) {
  const difficultyValue = number(difficulty);
  const accuracyValue = fraction(accuracy);
  const savedScore = number(score);
  if (difficultyValue === undefined || accuracyValue === undefined) {
    return <div className="score-derivation is-missing" role="status">难度或 ACC 未保存，无法展开片段分值。</div>;
  }
  const ratio = accuracyValue / 0.95;
  const adjustment = Math.abs(difficultyValue) * (ratio - 1);
  const calculatedScore = difficultyValue + adjustment;
  return <section className="score-derivation" aria-label="95% 对齐的片段分值推导">
    <header><strong>95% 对齐</strong><span>ACC = 95% 时，P = D</span></header>
    <div className="score-derivation-values">
      <div><span>难度 D</span><b>{formatted(difficultyValue, 5)}</b></div>
      <div><span>ACC</span><b>{formatted(accuracyValue * 100, 2)}%</b></div>
      <div><span>ACC / 0.95</span><b>{formatted(ratio, 5)}</b></div>
      <div><span>校准项</span><b>{formatted(adjustment, 5)}</b></div>
      <div className="score-derivation-result"><span>按式计算 P</span><b>{formatted(calculatedScore, 5)}</b></div>
      {savedScore !== undefined && <div><span>保存值 P</span><b>{formatted(savedScore, 5)}</b></div>}
    </div>
    <code>P = D + |D| × (ACC / 0.95 − 1)</code>
  </section>;
}

export function AccuracyWindows({ data }: { data: JsonRecord }) {
  const windows = Object.entries(record(data.windows));
  if (!windows.length) return <div className="flow-missing" role="status">未保存各判窗的逐事件 ACC。</div>;
  return <div className="accuracy-windows">{windows.map(([window, raw]) => {
    const value = record(raw);
    const accuracy = number(value.value_percent);
    return <article key={window}><span>{window} ms{data.scope === 'LN' ? ` · 尾判 ${Number(window) * 1.5} ms` : ''}</span><strong>{accuracy === undefined ? '不可评分' : `${formatted(accuracy)}%`}</strong><div className="accuracy-fill"><i style={{ width: `${Math.max(0, Math.min(100, accuracy ?? 0))}%` }} /></div>{typeof value.missing_reason === 'string' && <p>{value.missing_reason}</p>}</article>;
  })}</div>;
}

export function SelectionGraph({ data, analysisId, segmentId, dimensionId }: {
  data: JsonRecord; analysisId: string; segmentId: string; dimensionId: string;
}) {
  const selections = rows(data.order_and_rejections);
  return <div className="selection-graphs">{selections.map((item, index) => {
    const before = number(item.cumulative_seconds_before);
    const after = number(item.cumulative_seconds_after);
    const target = number(item.target_seconds);
    const span = Math.max(after ?? 0, target ?? 0, 1);
    const targetPosition = target === undefined ? undefined : Math.max(0, Math.min(100, target / span * 100));
    const reason = item.selected ? '已入选' : SELECTION_REASONS[String(item.reason)] ?? '预算外';
    return <article className={`selection-budget ${item.selected ? 'is-selected' : ''}`} key={index}>
      <header><strong>{BUCKETS[String(item.bucket)] ?? String(item.bucket)}</strong><span>{reason}</span></header>
      <div className="budget-rank"><b>#{formatted(item.difficulty_rank, 0)}</b><span>该桶难度排序</span><strong>{formatted(item.duration_seconds)}<small>s</small></strong><em className="budget-target">目标 {target === undefined ? '未保存' : `${formatted(target)} s`}</em></div>
      {after !== undefined ? <><div className="budget-track" role="img" aria-label={`${BUCKETS[String(item.bucket)] ?? String(item.bucket)}累计时长 ${formatted(after)} 秒，目标 ${target === undefined ? '未保存' : `${formatted(target)} 秒`}`}><i style={{ width: `${(before ?? 0) / span * 100}%` }} /><b style={{ left: `${(before ?? 0) / span * 100}%`, width: `${(after - (before ?? 0)) / span * 100}%` }} />{targetPosition !== undefined && <span className="budget-target-line" style={{ left: `${targetPosition}%` }} aria-hidden="true" />}</div><div className="timeline-axis"><span>入选前 {formatted(before)}s</span><span>{target === undefined ? '目标未保存' : `目标 ${formatted(target)}s`}</span><span>加入本段后 {formatted(after)}s</span></div></> : <p>难度排序未进入当前时长预算</p>}
      <div className="flow-metrics"><div><span>可评分 note</span><strong>{formatted(item.scorable_note_count, 0)}</strong></div><div><span>片段 ACC</span><strong>{fraction(item.accuracy) === undefined ? '—' : `${formatted(Number(fraction(item.accuracy)) * 100, 2)}%`}</strong></div><div><span>聚合权重</span><strong>{item.weight_fraction === null ? '—' : `${formatted(Number(item.weight_fraction) * 100, 3)}%`}</strong></div><div><span>本段表现</span><strong>{formatted(item.individual_score)}</strong></div></div>
      <ScoreDerivation difficulty={item.difficulty} accuracy={item.accuracy} score={item.individual_score} />
      <BudgetRanking analysisId={analysisId} dimensionId={dimensionId} segmentId={segmentId} bucket={String(item.bucket)} windowMs={Number(item.window_ms ?? data.window_ms ?? 100)} rank={number(item.difficulty_rank)} />
    </article>;
  })}{!selections.length && <p className="flow-missing">此结果未保存排序记录</p>}</div>;
}

export function FusionGraph({ data, fragmentId }: { data: JsonRecord; fragmentId?: string }) {
  const selections = rows(data.selection);
  const contributions = rows(data.contributions);
  return <div className="fusion-graphs">{contributions.map((contribution, index) => {
    const bucket = String(contribution.bucket);
    const selection = selections.find((item) => item.bucket === bucket);
    const aggregation = record(contribution.aggregation);
    const quality = record(contribution.quality);
    const fraction = number(selection?.weight_fraction);
    const individual = number(selection?.individual_score);
    const term = fraction !== undefined && individual !== undefined ? fraction * individual : undefined;
    const weighted = contribution.fusion === 'weighted';
    const recomputedDifficulty = aggregation.difficulty ?? contribution.difficulty;
    const recomputedAccuracy = aggregation.accuracy_fraction ?? contribution.accuracy_fraction;
    return <article className="fusion-graph" key={index}>
      <header><strong>{BUCKETS[bucket] ?? bucket} · {String(contribution.window_ms)} ms</strong><span>{contribution.available === false ? '数据缺失' : contribution.fusion === 'weighted' ? '片段加权' : contribution.fusion === 'recomputed' ? '拼接重算' : String(contribution.fusion)}</span></header>
      {weighted ? <><div className="fusion-equation">
        <div><span>本段表现 P</span><b>{formatted(individual)}</b></div><span>×</span><div><span>归一化权重 w</span><b>{fraction === undefined ? '—' : formatted(fraction, 6)}</b></div><span>→</span><div className="fusion-term"><span>{weighted ? '本段贡献 P × w' : '本段加权参考'}</span><b>{formatted(term, 5)}</b></div>
      </div>
      <div className="fusion-weight-track"><i style={{ width: `${Math.max(0, Math.min(100, (fraction ?? 0) * 100))}%` }} /></div>
      </> : contribution.fusion === 'recomputed' ? <JoinedAssembly data={record(aggregation.joined_components)} fragmentId={fragmentId} /> : null}
      {contribution.fusion === 'recomputed' && <ScoreDerivation difficulty={recomputedDifficulty} accuracy={recomputedAccuracy} score={contribution.score} />}
      <div className="fusion-total"><div><span>{weighted ? '所有入选片段 Σ(P × w)' : '同批片段拼接后重算'}</span><strong>{formatted(contribution.score, 5)}</strong></div><div><span>入选片段</span><b>{formatted(quality.selected_segments, 0)}</b></div><div><span>总权重</span><b>{formatted(aggregation.total_weight)}</b></div><div><span>覆盖率</span><b>{number(quality.coverage) === undefined ? '—' : `${formatted(Number(quality.coverage) * 100)}%`}</b></div></div>
      {typeof aggregation.formula === 'string' && <code className="flow-equation">{aggregation.formula}</code>}
      {contribution.available === false && <div className="flow-missing" role="status">{String(contribution.missing_reason ?? '此口径没有保存可用的聚合值。')}</div>}
    </article>;
  })}{!contributions.length && <div className="flow-missing">本片段未进入预算，不贡献最终能力值</div>}</div>;
}
