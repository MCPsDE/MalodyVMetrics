import { useEffect, useRef, useState } from 'react';
import { ArrowDown, Check, LoaderCircle, X } from 'lucide-react';
import { request } from '../api';
import type { JsonRecord } from '../types';
import { formatted, label, numericalMetrics, record, rows } from './model';
import { DensityStrip, PianoRoll } from './Timeline';
import RawStageData from './RawStageData';
import useDialogFocus from './useDialogFocus';

export default function ScanParseDetail({ scanId, path, onClose }: { scanId: string; path: string; onClose: () => void }) {
  const [data, setData] = useState<JsonRecord | null>(null);
  const [error, setError] = useState('');
  const dialogRef = useRef<HTMLElement>(null);
  useDialogFocus(dialogRef, true);
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    request<JsonRecord>(`/scans/${encodeURIComponent(scanId)}/parse-flow?replay_path=${encodeURIComponent(path)}`, {
      signal: controller.signal,
    })
      .then((value) => { if (active) setData(value); })
      .catch((failure: unknown) => {
        if (active && !controller.signal.aborted) {
          setError(failure instanceof Error ? failure.message : '解析数据读取失败');
        }
      });
    return () => { active = false; controller.abort(); };
  }, [scanId, path]);
  useEffect(() => {
    const listener = (event: KeyboardEvent) => { if (event.key === 'Escape') onClose(); };
    window.addEventListener('keydown', listener);
    return () => window.removeEventListener('keydown', listener);
  }, [onClose]);
  const item = record(data?.file);
  return <div className="flow-modal-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}><section ref={dialogRef} className="flow-modal" role="dialog" aria-modal="true" aria-label="文件解析与配对流程"><header><div><h2>文件解析与谱面配对</h2></div><button type="button" className="icon-button" onClick={onClose} aria-label="关闭"><X size={19} /></button></header>
    {!data ? <div className="flow-loading">{error || <LoaderCircle className="spin" size={22} />}</div> : <>
      <div className="flow-sources"><article><span>回放文件</span><strong>{String(item.replay_name ?? '')}</strong><code>{path}</code></article><article><span>精确配对谱面</span><strong>{String(item.chart_name ?? '未配对')}</strong><code>{String(item.chart_hash ?? '')}</code></article></div>
      {rows(data.nodes).map((node, index) => {
        const values = record(node.data);
        return <div key={String(node.stage)}><article className="flow-selected-stage"><header><span className="flow-stage-number">{String(index + 1).padStart(2, '0')}</span><h3>{label(String(node.stage))}</h3><span className="flow-data-state">{node.available === true ? '缓存数据' : '无快照'}</span></header><div className="flow-metrics">{numericalMetrics(values).map(([name, value]) => <div key={name}><span>{name}</span><strong>{formatted(value, 0)}</strong></div>)}</div>
          {node.stage === 'chart_parse' && <><DensityStrip density={record(data.density)} /><PianoRoll notes={rows(data.notes)} start={Number(data.view_start_ms ?? 0)} end={Number(data.view_end_ms ?? 8000)} original /></>}
          {node.stage === 'matching' && <div className="hash-match-graph"><code>{String(values.replay_chart_hash ?? '—')}</code><span>{values.matched ? <Check size={22} /> : <X size={22} />}</span><code>{String(values.chart_hash ?? '—')}</code><strong>{values.matched ? '哈希一致 · 可进入分析' : String(values.reason ?? '未配对')}</strong></div>}
          {typeof node.missing_reason === 'string' && <p className="flow-missing">{node.missing_reason}</p>}
          <RawStageData data={values} />
        </article>{index < rows(data.nodes).length - 1 && <div className="flow-outcome"><ArrowDown size={19} /></div>}</div>;
      })}
    </>}
  </section></div>;
}
