import { useEffect, useRef, useState, type CSSProperties } from 'react';
import { AlertCircle, Check, GitBranch } from 'lucide-react';
import type { ScanFile } from './types';
import ScanParseDetail from './flow/ScanParseDetail';

export default function ScanFileList({ files, scanId }: { files: ScanFile[]; scanId?: string }) {
  const [scrollTop, setScrollTop] = useState(0);
  const [selectedPath, setSelectedPath] = useState('');
  const scrollRef = useRef<HTMLDivElement>(null);
  const rowHeight = 72;
  const viewportHeight = 432;
  const overscan = 3;
  const maxScrollTop = Math.max(0, files.length * rowHeight - viewportHeight);
  const firstVisible = Math.floor(Math.min(scrollTop, maxScrollTop) / rowHeight);
  const start = Math.max(0, firstVisible - overscan);
  const visibleCount = Math.ceil(viewportHeight / rowHeight) + overscan * 2;
  const visibleFiles = files.slice(start, start + visibleCount);
  const topPadding = start * rowHeight;
  const bottomPadding = Math.max(0, (files.length - start - visibleFiles.length) * rowHeight);

  useEffect(() => {
    setScrollTop(0);
    if (scrollRef.current) scrollRef.current.scrollTop = 0;
  }, [files]);

  return (
    <><div
      ref={scrollRef}
      className="scan-file-list"
      style={{ height: viewportHeight, '--scan-file-row-height': `${rowHeight}px` } as CSSProperties}
      onScroll={(event) => setScrollTop(event.currentTarget.scrollTop)}
    >
      {topPadding > 0 && <div className="scan-file-spacer" aria-hidden="true" style={{ height: topPadding }} />}
      {visibleFiles.map((file, index) => <ScanFileRow key={`${file.replay_path}-${start + index}`} file={file} onOpen={scanId && file.replay_path ? () => setSelectedPath(file.replay_path!) : undefined} />)}
      {bottomPadding > 0 && <div className="scan-file-spacer" aria-hidden="true" style={{ height: bottomPadding }} />}
      {!files.length && <div className="more-files">没有符合条件的文件</div>}
    </div>{selectedPath && scanId && <ScanParseDetail scanId={scanId} path={selectedPath} onClose={() => setSelectedPath('')} />}</>
  );
}

function ScanFileRow({ file, onOpen }: { file: ScanFile; onOpen?: () => void }) {
  const matched = file.status === 'matched';
  const description = file.reason
    ? `${file.chart_name ? `${file.chart_name} · ` : ''}${file.reason}`
    : file.chart_name || file.status || '等待分析';
  return (
    <div className="scan-file-row">
      <span className={`file-status-icon ${matched ? 'matched' : 'unmatched'}`}>
        <span className="sr-only">{matched ? '已匹配谱面' : '未匹配谱面'}</span>
        {matched ? <Check size={13} /> : <AlertCircle size={13} />}
      </span>
      <div className="scan-file-names">
        <strong title={file.replay_path}>{file.replay_name || file.replay_path || '未命名回放'}</strong>
        <span title={file.reason || file.chart_path || ''}>{description}</span>
      </div>
      {file.player_name && <span className="file-player" title={file.player_name}>{file.player_name}</span>}
      {onOpen && <button className="button button-quiet button-small" type="button" onClick={onOpen}><GitBranch size={14} />过程</button>}
    </div>
  );
}
