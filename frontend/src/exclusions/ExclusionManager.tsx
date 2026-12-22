import { useEffect, useState, type FormEvent } from 'react';
import { Ban, Check, FileAudio2, FileChartColumnIncreasing, LoaderCircle, Plus, Search, ShieldCheck, Trash2 } from 'lucide-react';
import { addReplayBlacklist, removeReplayBlacklist } from '../api';
import { blockChart, blockFile, loadChartBlacklist, loadPolicy, loadReplayBlacklist, savePolicy, unblockChart, type BlockedSource } from './api';

export function ExclusionPolicyToggle() {
  const [enabled, setEnabled] = useState(true);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    loadPolicy().then((policy) => { if (active) setEnabled(policy.exclude_vibro); })
      .catch((failure: unknown) => { if (active) setError(failure instanceof Error ? failure.message : '排除设置读取失败'); })
      .finally(() => { if (active) setBusy(false); });
    return () => { active = false; };
  }, []);
  async function change() {
    setBusy(true);
    setError('');
    try { const policy = await savePolicy(!enabled); setEnabled(policy.exclude_vibro); }
    catch (failure) { setError(failure instanceof Error ? failure.message : '设置保存失败'); }
    finally { setBusy(false); }
  }
  return <div className="vibro-policy"><label><input type="checkbox" checked={enabled} disabled={busy} onChange={() => void change()} /><span className="policy-switch" aria-hidden="true" /><strong>排除 Vibro 标签谱面</strong><span className="policy-badge">{busy ? '读取中' : enabled ? '已启用' : '已关闭'}</span></label>{error && <span className="flow-error" role="alert">{error}</span>}</div>;
}

export function ChartBlacklistAction({ chartHash, name, initiallyBlocked }: { chartHash: string; name: string; initiallyBlocked: boolean }) {
  const [blocked, setBlocked] = useState(initiallyBlocked);
  const [reason, setReason] = useState('手动排除谱面');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => { setBlocked(initiallyBlocked); }, [chartHash, initiallyBlocked]);
  async function change() {
    setBusy(true);
    setError('');
    try {
      if (blocked) await unblockChart(chartHash);
      else await blockChart(chartHash, reason.trim() || '手动排除谱面', name);
      setBlocked(!blocked);
    } catch (failure) { setError(failure instanceof Error ? failure.message : '操作失败'); }
    finally { setBusy(false); }
  }
  return <div className="chart-blacklist-control"><label>谱面排除原因<input value={reason} maxLength={500} onChange={(event) => setReason(event.target.value)} /></label><button className={`button ${blocked ? 'button-secondary' : 'button-danger'}`} disabled={busy} type="button" onClick={() => void change()}><Ban size={15} />{busy ? '保存中…' : blocked ? '恢复此谱面的全部回放' : '拉黑此谱面 · 排除全部对应回放'}</button>{blocked && <span className="blacklist-saved"><Check size={14} />已保存，从下次分析生效</span>}{error && <span className="flow-error">{error}</span>}</div>;
}

export default function ExclusionManager() {
  const [kind, setKind] = useState<'replay' | 'chart'>('replay');
  const [inputMode, setInputMode] = useState<'path' | 'hash'>('path');
  const [input, setInput] = useState('');
  const [reason, setReason] = useState('');
  const [query, setQuery] = useState('');
  const [replays, setReplays] = useState<BlockedSource[]>([]);
  const [charts, setCharts] = useState<BlockedSource[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  async function load() {
    const [replayList, chartList] = await Promise.all([loadReplayBlacklist(), loadChartBlacklist()]);
    setReplays(replayList.items);
    setCharts(chartList.items);
  }
  useEffect(() => {
    let active = true;
    Promise.all([loadReplayBlacklist(), loadChartBlacklist()]).then(([replayList, chartList]) => {
      if (active) { setReplays(replayList.items); setCharts(chartList.items); }
    }).catch((failure: unknown) => { if (active) setError(failure instanceof Error ? failure.message : '黑名单读取失败'); });
    return () => { active = false; };
  }, []);
  async function add(event: FormEvent) {
    event.preventDefault();
    setBusy(true); setError(''); setNotice('');
    try {
      const description = reason.trim() || '用户手动排除';
      if (inputMode === 'path') await blockFile(input.trim(), kind, description);
      else if (kind === 'replay') await addReplayBlacklist(input.trim(), description);
      else await blockChart(input.trim(), description);
      setInput(''); setReason(''); setNotice('已保存，新分析会应用此排除规则');
      await load();
    } catch (failure) { setError(failure instanceof Error ? failure.message : '保存失败'); }
    finally { setBusy(false); }
  }
  async function remove(source: BlockedSource) {
    setBusy(true); setError(''); setNotice('');
    try {
      if (source.replay_sha256) await removeReplayBlacklist(source.replay_sha256);
      else if (source.chart_hash) await unblockChart(source.chart_hash);
      await load();
      setNotice('已恢复，此数据可再次参与后续分析');
    } catch (failure) { setError(failure instanceof Error ? failure.message : '恢复失败'); }
    finally { setBusy(false); }
  }
  const items = (kind === 'replay' ? replays : charts).filter((item) =>
    `${item.name ?? ''} ${item.reason} ${item.replay_sha256 ?? item.chart_hash}`.toLowerCase().includes(query.toLowerCase()),
  );
  return <div className="exclusions-workspace">
    <section className="surface exclusion-policy-surface"><div className="section-heading"><div className="section-icon"><ShieldCheck size={20} /></div><h2>分析排除设置</h2></div><ExclusionPolicyToggle /><p className="exclusion-policy-note">更改对后续分析生效</p></section>
    <section className="surface blacklist-manager">
      <header className="blacklist-header"><h2>黑名单</h2><div className="glass-segmented" role="group" aria-label="黑名单类型"><button type="button" aria-pressed={kind === 'replay'} className={kind === 'replay' ? 'active' : ''} onClick={() => setKind('replay')}><FileAudio2 size={15} />回放 <b>{replays.length}</b></button><button type="button" aria-pressed={kind === 'chart'} className={kind === 'chart' ? 'active' : ''} onClick={() => setKind('chart')}><FileChartColumnIncreasing size={15} />谱面 <b>{charts.length}</b></button></div></header>
      <form className="blacklist-add-form" onSubmit={(event) => void add(event)}>
        <label>添加方式<select value={inputMode} onChange={(event) => setInputMode(event.target.value as 'path' | 'hash')}><option value="path">本机文件路径</option><option value="hash">{kind === 'replay' ? 'SHA-256' : '谱面哈希'}</option></select></label>
        <label className="blacklist-source-field">{inputMode === 'path' ? '文件完整路径' : kind === 'replay' ? '回放 SHA-256' : '谱面 MD5 / SHA-256'}<input required value={input} onChange={(event) => setInput(event.target.value)} placeholder={inputMode === 'path' ? '输入完整回放或谱面文件路径' : '粘贴哈希'} spellCheck={false} /></label>
        <label>排除原因<input value={reason} maxLength={500} onChange={(event) => setReason(event.target.value)} placeholder="调试成绩 / 非真实游玩" /></label>
        <button className="button button-primary" type="submit" disabled={busy || !input.trim()}>{busy ? <LoaderCircle className="spin" size={15} /> : <Plus size={15} />}加入黑名单</button>
      </form>
      {error && <div role="alert" className="flow-error">{error}</div>}{notice && <div role="status" className="blacklist-saved"><Check size={15} />{notice}</div>}
      <label className="glass-search"><Search size={17} aria-hidden="true" /><span className="sr-only">搜索黑名单</span><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索原因、名称、哈希" /></label>
      <div className="blacklist-records">{items.map((item) => <article key={item.replay_sha256 ?? item.chart_hash}><span className="blocked-file-icon">{kind === 'replay' ? <FileAudio2 size={20} /> : <FileChartColumnIncreasing size={20} />}</span><div><strong>{item.name || item.reason}</strong><code>{item.replay_sha256 ?? item.chart_hash}</code><span>{item.reason} · {new Date(item.updated_at).toLocaleString('zh-CN')}</span></div><button className="button button-quiet" type="button" disabled={busy} onClick={() => void remove(item)}><Trash2 size={15} />恢复</button></article>)}{!items.length && <div className="blacklist-empty"><ShieldCheck size={30} /><strong>当前没有排除记录</strong><span>也可从 Best List 的片段详情直接拉黑回放或谱面</span></div>}</div>
      <footer className="blacklist-footnote">黑名单只影响后续分析；历史结果保留当时的配置与分值。谱面规则会排除该谱面的全部回放。</footer>
    </section>
  </div>;
}
