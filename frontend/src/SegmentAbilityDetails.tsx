import type { DimensionRecord, JsonRecord } from './types';
import {
  bucketLabel,
  formatNumber,
  fusionLabel,
  numeric,
  selectedBuckets,
  type LifecycleBudgetScores,
} from './segmentLifecycleView';

type SegmentAbilityDetailsProps = {
  segmentData: JsonRecord;
  dimensions: DimensionRecord[];
  budgets: LifecycleBudgetScores[];
  missingReason?: string | null;
};

export default function SegmentAbilityDetails(props: SegmentAbilityDetailsProps) {
  const dimension = props.dimensions.find((item) => item.id === props.segmentData.dimension_id);
  const buckets = selectedBuckets(props.segmentData);
  const scores = props.budgets.flatMap((budget) => budget.rows.flatMap((row) => row.score === undefined ? [] : [row.score]));
  const scaleMin = Math.min(0, ...scores);
  const scaleMax = Math.max(0, ...scores);
  const scaleRange = scaleMax - scaleMin || 1;
  const zeroPosition = -scaleMin / scaleRange * 100;
  const hasMissingScore = props.budgets.some((budget) => budget.rows.some((row) => row.score === undefined));
  const formattedExposure = (value: number) => new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 }).format(value);

  return (
    <div className="lineage-ability-details">
      <dl className="lineage-metrics">
        <div className="lineage-metric"><dt>当前片段融合值</dt><dd className="lineage-primary-value">{formatNumber(props.segmentData.score)}</dd></div>
        <div className="lineage-metric"><dt>实际判窗</dt><dd>{numeric(props.segmentData.window_ms) === undefined ? '未保存' : `${formatNumber(props.segmentData.window_ms, 0)} ms`}</dd></div>
        {numeric(props.segmentData.difficulty) !== undefined && <div className="lineage-metric"><dt>片段难度 D</dt><dd>{formatNumber(props.segmentData.difficulty)}</dd></div>}
        {numeric(props.segmentData.accuracy) !== undefined && <div className="lineage-metric"><dt>片段 ACC</dt><dd>{formatNumber(props.segmentData.accuracy, 2)}%</dd></div>}
      </dl>
      <p className="lineage-score-explanation">
        {dimension?.label || String(props.segmentData.dimension_id ?? '维度未保存')} · 以下是当前片段实际入选桶的维度聚合值。
        每行明确标注判窗和融合口径；对比口径仅显示该桶与判窗下已保存的值。
      </p>
      {buckets === undefined ? (
        <p className="lineage-stage-missing-reason">未保存片段入选预算桶，不能确认它参与了哪些聚合值。</p>
      ) : !buckets.length ? (
        <p className="lineage-stage-missing-reason">当前片段未进入预算桶，不参与维度聚合。</p>
      ) : (
        <div className="lineage-budget-score-list">
          {props.budgets.map((budget) => {
            const effective = numeric(budget.quality?.effective_seconds);
            const target = numeric(budget.quality?.target_seconds);
            const coverage = effective !== undefined && target !== undefined && target > 0 ? effective / target * 100 : undefined;
            const exposure = effective !== undefined && target !== undefined
              ? `${formattedExposure(effective)} / ${formattedExposure(target)} s`
              : undefined;
            const segmentCount = numeric(budget.quality?.selected_segments);
            const replayCount = numeric(budget.quality?.selected_replay_count);
            const chartCount = numeric(budget.quality?.selected_chart_count);
            return (
              <section className="lineage-budget-card" key={budget.bucket} aria-label={`${bucketLabel(budget.bucket)}预算贡献`}>
                <h4>{bucketLabel(budget.bucket)} <span>实际入选</span></h4>
                {coverage !== undefined && (
                  <div className="lineage-budget-coverage">
                    <span>有效曝光 <b>{exposure}</b> · 覆盖率 {formatNumber(coverage, 1)}%</span>
                    <meter min={0} max={100} value={Math.min(100, Math.max(0, coverage))} aria-label={`${bucketLabel(budget.bucket)}预算覆盖率 ${formatNumber(coverage, 1)}%`} />
                  </div>
                )}
                {(segmentCount !== undefined || replayCount !== undefined || chartCount !== undefined) && (
                  <p className="lineage-budget-count">
                    {segmentCount !== undefined && <>入选片段 {formatNumber(segmentCount, 0)}</>}
                    {segmentCount !== undefined && replayCount !== undefined && ' · '}
                    {replayCount !== undefined && <>贡献回放 {formatNumber(replayCount, 0)}</>}
                    {replayCount !== undefined && chartCount !== undefined && ' · '}
                    {chartCount !== undefined && <>贡献谱面 {formatNumber(chartCount, 0)}</>}
                  </p>
                )}
                {budget.rows.map((row) => {
                  const position = row.score === undefined ? zeroPosition : (row.score - scaleMin) / scaleRange * 100;
                  return (
                    <div className="lineage-budget-score" key={row.fusion ?? 'missing-fusion'}>
                      <div className="lineage-score-context">
                        <strong>{fusionLabel(row.fusion)}</strong>
                        <span>{row.windowMs === undefined ? '判窗未保存' : `${formatNumber(row.windowMs, 0)} ms`}{row.selectedFusion ? ' · 分析选定口径' : ''}</span>
                      </div>
                      <b className="lineage-aggregate-value">{formatNumber(row.score)}</b>
                      {row.score !== undefined ? (
                        <div className="lineage-score-bar" aria-hidden="true">
                          <span className="lineage-score-zero" style={{ left: `${zeroPosition}%` }} />
                          <span className="lineage-score-fill" style={{ left: `${Math.min(position, zeroPosition)}%`, width: `${Math.abs(position - zeroPosition)}%` }} />
                        </div>
                      ) : <p className="lineage-stage-missing-reason">{row.missingReason}</p>}
                      {row.source && <span className="lineage-score-source">{row.source === 'lifecycle' ? '生命周期贡献记录' : '分析结果已保存的维度单元格'}</span>}
                    </div>
                  );
                })}
              </section>
            );
          })}
          {scores.length > 0 && <p className="lineage-score-scale">聚合值共用量尺：{formatNumber(scaleMin)} → {formatNumber(scaleMax)}</p>}
        </div>
      )}
      {hasMissingScore && props.missingReason && <p className="lineage-stage-missing-reason">{props.missingReason}</p>}
    </div>
  );
}
