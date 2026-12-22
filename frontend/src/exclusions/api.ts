import { request } from '../api';

export type BlockedSource = {
  replay_sha256?: string;
  chart_hash?: string;
  name?: string;
  reason: string;
  created_at: string;
  updated_at: string;
};

export const loadReplayBlacklist = () => request<{ items: BlockedSource[] }>('/replay-blacklist');
export const loadChartBlacklist = () => request<{ items: BlockedSource[] }>('/chart-blacklist');
export const loadPolicy = () => request<{ exclude_vibro: boolean }>('/exclusion-settings');
export const savePolicy = (exclude_vibro: boolean) => request<{ exclude_vibro: boolean }>('/exclusion-settings', { method: 'PUT', body: JSON.stringify({ exclude_vibro }) });
export const blockChart = (chart_hash: string, reason: string, name = '') => request('/chart-blacklist', { method: 'PUT', body: JSON.stringify({ chart_hash, reason, name }) });
export const unblockChart = (hash: string) => request(`/chart-blacklist/${encodeURIComponent(hash)}`, { method: 'DELETE' });
export const blockFile = (path: string, kind: string, reason: string) => request('/blacklist-file', { method: 'POST', body: JSON.stringify({ path, kind, reason }) });
