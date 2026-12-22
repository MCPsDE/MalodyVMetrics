import { useEffect, useMemo, useState } from 'react';
import { ChevronLeft, ChevronRight } from 'lucide-react';
import type { JsonRecord } from '../types';
import { formatted, number } from './model';

export default function InputEventTimeline({ events, start, end }: {
  events: JsonRecord[];
  start: number;
  end: number;
}) {
  const [page, setPage] = useState(0);
  const first = Math.min(start, end);
  const last = Math.max(start + 1, end);
  const span = last - first;
  const pixelWidth = 904;
  const points = useMemo(() => {
    const pointMap = new Map<string, {
      column: number;
      lane: number;
      pressed: boolean;
      count: number;
      firstTime: number;
      lastTime: number;
    }>();
    for (const event of events) {
      const time = number(event.time_ms);
      const lane = Number(event.lane);
      if (time === undefined || !Number.isFinite(lane) || lane < 0 || lane > 3 || time < first || time > last) continue;
      const column = Math.min(pixelWidth - 1, Math.floor((time - first) / span * pixelWidth));
      const pressed = event.kind === 'indexed_down';
      const key = `${lane}:${pressed ? 'down' : 'up'}:${column}`;
      const point = pointMap.get(key);
      if (point) {
        point.count += 1;
        point.firstTime = Math.min(point.firstTime, time);
        point.lastTime = Math.max(point.lastTime, time);
      } else {
        pointMap.set(key, { column, lane, pressed, count: 1, firstTime: time, lastTime: time });
      }
    }
    return [...pointMap.values()];
  }, [events, first, last, span]);
  const x = (time: number) => 72 + (time - first) / span * pixelWidth;
  const pageSize = 50;
  const totalPages = Math.max(1, Math.ceil(events.length / pageSize));
  const currentPage = Math.min(page, totalPages - 1);
  const pageEvents = events.slice(currentPage * pageSize, (currentPage + 1) * pageSize);
  useEffect(() => setPage(0), [start, end]);

  return <figure className="input-event-timeline">
    <div className="input-event-heading"><h4>回放输入事件</h4><strong>{points.length.toLocaleString('zh-CN')} 次</strong></div>
    {events.length ? <svg viewBox="0 0 1000 224" role="img" aria-label={`${events.length} 次按下与抬起输入事件，按像素密度合并显示`}>
      {[0, 1, 2, 3].map((lane) => <g key={lane}>
        <rect className="input-event-lane" x="72" y={14 + lane * 46} width="904" height="38" rx="7" />
        <text className="input-event-lane-label" x="24" y={38 + lane * 46}>{lane + 1}</text>
      </g>)}
      {[0, 1, 2, 3, 4].map((tick) => {
        const time = first + span * tick / 4;
        const position = x(time);
        return <g key={tick}>
          <line className="input-event-grid" x1={position} x2={position} y1="12" y2="198" />
          <text className="input-event-time" x={position} y="218" textAnchor={tick === 4 ? 'end' : tick === 0 ? 'start' : 'middle'}>{formatted(time / 1000, 2)}s</text>
        </g>;
      })}
      {points.map(({ column, lane, pressed, count, firstTime, lastTime }) => {
        const eventX = 72 + (column + 0.5) / pixelWidth * pixelWidth;
        const eventY = 33 + lane * 46;
        const radius = Math.min(7, 2.5 + Math.log2(count));
        return <g key={`${column}-${lane}-${pressed ? 'down' : 'up'}`} className={`input-event-point ${pressed ? 'is-down' : 'is-up'}`}>
          {pressed ? <circle cx={eventX} cy={eventY} r={radius} /> : <path d={`M${eventX - radius},${eventY - radius} L${eventX + radius},${eventY + radius} M${eventX + radius},${eventY - radius} L${eventX - radius},${eventY + radius}`} />}
          <title>{`${pressed ? '按下' : '抬起'} · 轨道 ${lane + 1} · ${count} 次 · ${formatted(firstTime, 2)}–${formatted(lastTime, 2)} ms`}</title>
        </g>;
      })}
    </svg> : <div className="input-event-empty">当前时间范围没有保存按下或抬起事件。</div>}
    <figcaption><span className="input-event-key is-down" />按下 <span className="input-event-key is-up" />抬起 <span>{formatted(first, 0)}–{formatted(last, 0)} ms</span></figcaption>
    {events.length > 0 && <>
      <div className="input-event-table-wrap" role="region" aria-label="回放原始按键事件明细" tabIndex={0}>
        <table><thead><tr><th scope="col">序号</th><th scope="col">时间 / ms</th><th scope="col">轨道</th><th scope="col">事件</th></tr></thead>
          <tbody>{pageEvents.map((event, index) => <tr key={`${currentPage * pageSize + index}-${event.time_ms}-${event.lane}`}>
            <td>{(currentPage * pageSize + index + 1).toLocaleString('zh-CN')}</td>
            <td>{formatted(event.time_ms, 2)}</td>
            <td>{Number(event.lane) + 1}</td>
            <td>{event.kind === 'indexed_down' ? '按下' : '抬起'}</td>
          </tr>)}</tbody>
        </table>
      </div>
      <div className="input-event-pagination">
        <span>{(currentPage * pageSize + 1).toLocaleString('zh-CN')}–{Math.min((currentPage + 1) * pageSize, events.length).toLocaleString('zh-CN')} / {events.length.toLocaleString('zh-CN')}</span>
        <button type="button" aria-label="上一页输入事件" disabled={currentPage === 0} onClick={() => setPage(currentPage - 1)}><ChevronLeft size={17} /></button>
        <button type="button" aria-label="下一页输入事件" disabled={currentPage + 1 >= totalPages} onClick={() => setPage(currentPage + 1)}><ChevronRight size={17} /></button>
      </div>
    </>}
  </figure>;
}
