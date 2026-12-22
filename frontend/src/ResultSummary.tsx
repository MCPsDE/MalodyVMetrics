import { Activity, Database, FileClock, Gauge, ScanSearch, Sparkles, Target, X, Zap } from 'lucide-react';

type Props = {
  playerName?: string;
  analysisId: string;
  createdAt?: string;
  isExample: boolean;
  rcScore: string;
  lnScore: string;
  period: string;
  windowMs: number;
  coverage?: number;
  exposure: string;
  segmentCount: string;
  replayCount: string;
  chartCount: string;
  onOpenScan: () => void;
  onClearExample: () => void;
};

export default function ResultSummary(props: Props) {
  return <section className="player-overview surface" aria-label="玩家能力总览">
    <header className="result-title-row">
      <div className="result-profile">
        <div className="player-avatar">{(props.playerName || 'M').slice(0, 1).toUpperCase()}</div>
        <div>
          <div className="result-title-line">
            <h2>{props.playerName || '玩家分析'}</h2>
            <span className={props.isExample ? 'example-badge' : 'live-badge'}>
              {props.isExample ? <Sparkles size={14} /> : <span />}
              {props.isExample ? '示例' : '分析结果'}
            </span>
          </div>
          <div className="overview-source-stats">
            <span><Zap size={15} /><b>{props.segmentCount}</b> 片段</span>
            <span><FileClock size={15} /><b>{props.replayCount}</b> 回放</span>
            <span><Database size={15} /><b>{props.chartCount}</b> 谱面</span>
          </div>
        </div>
      </div>
      <div className="result-top-actions">
        {props.isExample && <button className="button button-quiet" onClick={props.onClearExample} type="button"><X size={16} />关闭示例</button>}
        <button className="button button-primary" onClick={props.onOpenScan} type="button"><ScanSearch size={18} />新建分析</button>
      </div>
    </header>
    <div className="overview-scores">
      <div className="overview-score">
        <div className="overview-score-label"><Gauge size={20} /><span>RC</span></div>
        <strong>{props.rcScore}</strong>
        <span className="overview-score-context">{props.period} · {props.windowMs} ms</span>
      </div>
      <div className="overview-score">
        <div className="overview-score-label"><Activity size={20} /><span>LN</span></div>
        <strong>{props.lnScore}</strong>
        <span className="overview-score-context">{props.period} · {props.windowMs} ms</span>
      </div>
      <div className={`overview-coverage ${props.coverage !== undefined && props.coverage < 90 ? 'is-low' : ''}`}>
        <div className="overview-score-label"><Target size={20} /><span>有效时长覆盖</span></div>
        <strong>{props.coverage === undefined ? '—' : `${props.coverage.toFixed(1)}%`}</strong>
        <div className="overview-coverage-track" aria-hidden="true"><span style={{ width: `${Math.min(100, Math.max(0, props.coverage ?? 0))}%` }} /></div>
        <span className="overview-score-context">{props.exposure}</span>
      </div>
    </div>
    {!props.isExample && <details className="result-record-meta">
      <summary>分析记录{props.createdAt ? ` · ${new Date(props.createdAt).toLocaleString('zh-CN')}` : ''}</summary>
      <code>{props.analysisId}</code>
    </details>}
  </section>;
}
