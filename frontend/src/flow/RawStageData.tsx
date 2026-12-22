import { useId, useState } from 'react';
import { ChevronDown } from 'lucide-react';

export default function RawStageData({ data }: { data: unknown }) {
  const [open, setOpen] = useState(false);
  const rawId = `raw-stage-${useId().replaceAll(':', '')}`;
  const summaryId = `${rawId}-summary`;
  let serialized: string | null = null;
  let serializationError = '';
  if (data !== null && data !== undefined) {
    try {
      serialized = JSON.stringify(data, null, 2) ?? '';
    } catch (error) {
      serializationError = error instanceof Error ? error.message : '原始数据无法序列化。';
    }
  }
  return <details className="flow-raw" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary id={summaryId} aria-controls={rawId}>原始阶段数据 <ChevronDown size={13} /></summary>
    {open && <div id={rawId} className="flow-raw-panel" role="region" aria-labelledby={summaryId}>
      {data === null || data === undefined
        ? <div className="flow-raw-status" role="status">此阶段没有保存原始快照。</div>
        : serializationError
          ? <div className="flow-raw-status is-error" role="alert">原始快照读取失败：{serializationError}</div>
          : <pre>{serialized}</pre>}
    </div>}
  </details>;
}
