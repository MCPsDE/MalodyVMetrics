import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { readFile, mkdir, mkdtemp, readdir, rm, writeFile } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, extname, join, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

const frontendRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const distributionRoot = resolve(process.env.MVM_BROWSER_DIST || join(frontendRoot, 'dist'));
const edgeCandidates = [
  process.env.MALODY_METRICS_BROWSER,
  join(process.env['PROGRAMFILES(X86)'] || '', 'Microsoft Edge', 'Application', 'msedge.exe'),
  join(process.env.PROGRAMFILES || '', 'Microsoft Edge', 'Application', 'msedge.exe'),
  join(process.env.PROGRAMFILES || '', 'Google', 'Chrome', 'Application', 'chrome.exe'),
];
const playwrightRoot = join(process.env.LOCALAPPDATA || '', 'ms-playwright');
const playwrightChromiumPaths = existsSync(playwrightRoot)
  ? (await readdir(playwrightRoot))
    .filter((directory) => /^chromium-\d+$/.test(directory))
    .sort((left, right) => Number(right.slice('chromium-'.length)) - Number(left.slice('chromium-'.length)))
    .flatMap((directory) => [
      join(playwrightRoot, directory, 'chrome-win64', 'chrome.exe'),
      join(playwrightRoot, directory, 'chrome-headless-shell-win64', 'chrome-headless-shell.exe'),
    ])
  : [];
const browserPath = [...edgeCandidates, ...playwrightChromiumPaths]
  .find((candidate) => candidate && existsSync(candidate));

const dimensions = [
  {
    id: 'rc-total',
    label: 'RC 总值',
    level: 'total',
    scope: 'RC',
    score: 7.8,
    values: { regular: { 100: { weighted: 7.8, recomputed: 7.6 } } },
    quality: {
      regular: {
        100: {
          coverage: 0.8,
          effective_seconds: 800,
          target_seconds: 1000,
          selected_segments: 3000,
          selected_replay_count: 80,
          selected_chart_count: 200,
          selected_replay_ids: ['rc-replay'],
          selected_chart_hashes: ['rc-chart'],
          rejected_low_accuracy: 1,
          rejected_unavailable_accuracy: 1,
        },
      },
    },
  },
  {
    id: 'ln-total',
    label: 'LN 总值',
    level: 'total',
    scope: 'LN',
    score: 7.2,
    values: { regular: { 100: { weighted: 7.2, recomputed: 7.1 } } },
    quality: {
      regular: {
        100: {
          coverage: 0.91,
          effective_seconds: 910,
          target_seconds: 1000,
          selected_segments: 1000,
          selected_replay_count: 30,
          selected_chart_count: 60,
          selected_replay_ids: ['ln-replay'],
          selected_chart_hashes: ['ln-chart'],
          rejected_low_accuracy: 2,
          rejected_unavailable_accuracy: 0,
        },
      },
    },
  },
  {
    id: 'rc-stream',
    label: 'Stream',
    level: 'major',
    scope: 'RC',
    parent_id: 'rc-total',
    values: { regular: { 100: { weighted: 7.8, recomputed: 7.6 } } },
    quality: {
      regular: {
        100: {
          coverage: 0.94,
          effective_seconds: 940,
          target_seconds: 1000,
          rejected_low_accuracy: '3',
          rejected_unavailable_accuracy: '2',
        },
      },
    },
  },
  {
    id: 'ln-coordination',
    label: 'Coordination',
    level: 'major',
    scope: 'LN',
    parent_id: 'ln-total',
    values: { regular: { 100: { weighted: 7.3, recomputed: 7.1 } } },
    quality: {
      regular: {
        100: {
          coverage: 0.92,
          effective_seconds: 920,
          target_seconds: 1000,
          rejected_low_accuracy: 5,
          rejected_unavailable_accuracy: 1,
        },
      },
    },
  },
];

dimensions.push(...Array.from({ length: 12 }, (_, index) => ({
  id: `rc-test-major-${index + 1}`,
  label: `RC 测试类 ${index + 1}`,
  level: 'major',
  scope: 'RC',
  parent_id: 'rc-total',
  score: 6.5 + index / 10,
  values: { regular: { 100: { weighted: 6.5 + index / 10, recomputed: 6.4 + index / 10 } } },
})));

const segments = Array.from({ length: 4000 }, (_, index) => {
  const dimensionId = index % 2 === 0 ? 'rc-stream' : 'rc-jacks';
  const durationSeconds = 12 + index % 20;
  const startMs = index * 10000;
  const difficulty = 6 + (index % 12) / 10;
  const accuracy = index % 4 === 0 ? 94 : 98;
  const chartName = index === 3999 ? 'UniqueNeedleChart' : `Chart-${index % 300}`;
  return {
    id: `segment-${index}:100`,
    dimension_id: dimensionId,
    parent_id: 'rc-total',
    dimension_level: 'major',
    category: dimensionId === 'rc-stream' ? 'Stream' : 'Jacks',
    scope: 'RC',
    duration_seconds: durationSeconds,
    start_ms: startMs,
    end_ms: startMs + durationSeconds * 1000,
    difficulty,
    accuracy,
    score: difficulty * accuracy / 100,
    window_ms: 100,
    fusion: 'weighted',
    replay_name: `Replay-${index % 100}`,
    chart_name: chartName,
    source: 'malody',
    duration_class: 'regular',
    selected_for_budgets: ['regular'],
    replay_id: `replay-${index % 100}`,
    chart_hash: `hash-${index % 300}`,
  };
});

const analysis = {
  analysis_id: 'browser-analysis',
  player_name: 'Browser Test Player',
  dimensions,
  segments,
  exclusions: { '对齐失败': 1 },
  exclusion_units: { '对齐失败': '回放' },
  summary: {
    coverage: 0.85,
    effective_seconds: 850,
    target_seconds: 1000,
    segment_count: 3000,
    replay_count: 80,
    chart_count: 200,
  },
  configuration: {
    module_selection: { fusion: 'recompute-joined' },
    compare_fusion: false,
    parameters: { miss_windows_ms: [100] },
  },
  configuration_snapshot: {
    parameters: { miss_windows_ms: [100] },
    module_selection: { fusion: ['recompute-joined'] },
  },
};

const flowReplayRef = 'flow-replay-sha';
const savedFlow = {
  workflow: {
    schema_version: 1,
    status: 'completed',
    current_stage: 'complete',
    stages: [
      { stage: 'chart_parse', status: 'completed', processed: 1, total: 1, rejected: 0 },
      { stage: 'replay_parse', status: 'completed', processed: 1, total: 1, rejected: 0 },
      { stage: 'alignment', status: 'completed', processed: 1, total: 1, rejected: 0 },
      { stage: 'classification', status: 'completed', processed: 1, total: 1, rejected: 0 },
      { stage: 'segmentation', status: 'completed', processed: 1, total: 1, rejected: 0 },
    ],
  },
  status_counts: { completed: 1 },
  items: [{
    replay_sha256: flowReplayRef,
    file_name: 'transparent-flow.mrv',
    player_name: 'Browser Test Player',
    status: 'completed',
    segment_count: 3,
    selected_count: 2,
  }],
  total: 1,
  offset: 0,
  limit: 40,
};
const replayFlowDetail = {
  replay: {
    replay_sha256: flowReplayRef,
    file_name: 'transparent-flow.mrv',
    player_name: 'Browser Test Player',
    status: 'completed',
    stages: {},
  },
  nodes: [
    { stage: 'chart_parse', available: true, data: { key_count: 4, notes: { note_count: 120, tap_count: 100, hold_count: 20, lane_counts: { 0: 30, 1: 30, 2: 30, 3: 30 }, duration_seconds: 48 } } },
    { stage: 'replay_parse', available: true, data: { record_count: 250, frame_count: 800, source: 'malody', format: 'mrv' } },
    { stage: 'alignment', available: true, data: { validated: true, head_observations: { observation_count: 120, matched_count: 119, unmatched_count: 1, unscorable_count: 0, kind_counts: { tap: 100, hold_head: 20 }, delta_ms: { min: -28, max: 32, mean: 1.4, mean_absolute: 7.2, early_count: 55, late_count: 64 } }, hold_tail_observations: { observation_count: 20 } } },
    { stage: 'classification', available: true, data: { interval_count: 6, mode: '4k', family_counts: { Stream: 3, Jacks: 2 }, subtype_counts: { Trills: 2, Rolls: 1 } } },
    { stage: 'labels', available: true, data: { dimension_count: 2, dimensions: [{ dimension_id: 'rc-stream', label: 'Stream' }] } },
    { stage: 'sparse_excerpt', available: true, data: { dimension_count: 2 } },
    { stage: 'segmentation', available: true, data: { break_gap_seconds: 2, minimum_seconds: 5, fragment_count: 3, rejected_short_count: 1, duration_class_counts: { burst: 1, regular: 2 } } },
  ],
  dimensions: {
    'rc-stream': {
      labels: { merged_interval_count: 2, covered_seconds: 12 },
      sparse_excerpt: { source_note_count: 120, retained_note_count: 42, removed_note_count: 78 },
      segmentation: { fragment_count: 2, rejected_short_count: 0, duration_class_counts: { burst: 1, regular: 1 } },
    },
  },
};

const scan = {
  scan_id: 'browser-scan',
  status: 'completed',
  progress: 100,
  players: [{ key: 'browser-player', name: 'Browser Test Player', replay_count: 1 }],
  files: [{
    replay_path: 'test-replays/replay.mrv',
    replay_name: 'replay.mrv',
    chart_path: 'test-charts/chart.mc',
    chart_name: 'chart.mc',
    player_name: 'Browser Test Player',
    status: 'matched',
    eligible: true,
  }],
  items: [{
    replay_path: 'test-replays/replay.mrv',
    chart_path: 'test-charts/chart.mc',
    player_key: 'browser-player',
    eligible: true,
  }],
  replay_count: 1,
  matched_count: 1,
  eligible_count: 1,
  rejected_count: 0,
  exclusions: {},
  exclusion_units: {},
  module_config: { module_selection: {}, module_parameters: {} },
};

const historicalScan = {
  ...scan,
  scan_id: 'older-browser-scan',
  message: '旧有扫描任务',
};
const historicalScanSummary = {
  ...historicalScan,
  status: 'scanning',
  progress: 68.125,
};

let scanPostCount = 0;
let scanGetCount = 0;
let scanHistoryGetCount = 0;
let analysisHistoryGetCount = 0;
let segmentPageRequestCount = 0;
let segmentChartDataRequestCount = 0;
let savedSettingsPayload;
let holdScanResponses = false;
let releaseHeldScan = false;

const activeScan = {
  ...scan,
  status: 'scanning',
  progress: 15.125,
  players: [],
  files: [],
  items: [],
  replay_count: 0,
  matched_count: 0,
  eligible_count: 0,
  rejected_count: 0,
  message: '解析谱面（0/1）',
};

function sendJson(response, value) {
  response.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
  response.end(JSON.stringify(value));
}

function createMockServer() {
  return createServer(async (request, response) => {
    const requestUrl = new URL(request.url || '/', 'http://127.0.0.1');
    if (requestUrl.pathname === '/api/health') return sendJson(response, { ok: true });
    if (requestUrl.pathname === '/api/settings') {
      if (request.method === 'PUT') {
        const chunks = [];
        for await (const chunk of request) chunks.push(chunk);
        savedSettingsPayload = JSON.parse(Buffer.concat(chunks).toString('utf8'));
        return sendJson(response, { ok: true });
      }
      return sendJson(response, {
        replay_dir: 'test-replays',
        chart_dir: 'test-charts',
        module_selection: {},
        module_parameters: {},
        parameters: { miss_windows_ms: [100] },
      });
    }
    if (requestUrl.pathname === '/api/sources') return sendJson(response, { sources: [] });
    if (requestUrl.pathname === '/api/modules') return sendJson(response, { modules: [] });
    if (requestUrl.pathname === '/api/modules/candidates') return sendJson(response, { modules: [] });
    if (requestUrl.pathname === '/api/scans' && request.method === 'GET') {
      scanHistoryGetCount += 1;
      return sendJson(response, {
        items: [{
          scan_id: historicalScan.scan_id,
          status: historicalScanSummary.status,
          progress: historicalScanSummary.progress,
          message: historicalScan.message,
          created_at: '2026-01-01T00:00:00Z',
          replay_count: historicalScan.replay_count,
          matched_count: historicalScan.matched_count,
          eligible_count: historicalScan.eligible_count,
          rejected_count: historicalScan.rejected_count,
          cancelable: false,
        }],
        total: 1,
        limit: Number(requestUrl.searchParams.get('limit') || 20),
        offset: Number(requestUrl.searchParams.get('offset') || 0),
      });
    }
    if (requestUrl.pathname === '/api/scans' && request.method === 'POST') {
      scanPostCount += 1;
      return sendJson(response, holdScanResponses && !releaseHeldScan ? activeScan : scan);
    }
    if (requestUrl.pathname === `/api/scans/${historicalScan.scan_id}`) {
      scanGetCount += 1;
      return sendJson(response, historicalScan);
    }
    if (requestUrl.pathname === `/api/scans/${scan.scan_id}`) {
      scanGetCount += 1;
      return sendJson(response, holdScanResponses && !releaseHeldScan ? activeScan : scan);
    }
    if (requestUrl.pathname === '/api/analyses' && request.method === 'POST') {
      return sendJson(response, { job_id: 'browser-job', status: 'queued' });
    }
    if (requestUrl.pathname === '/api/jobs/browser-job' || requestUrl.pathname === '/api/jobs/browser-job/progress') {
      return sendJson(response, { id: 'browser-job', status: 'completed', analysis_id: analysis.analysis_id });
    }
    if (requestUrl.pathname === '/api/analyses' && request.method === 'GET') {
      analysisHistoryGetCount += 1;
      return sendJson(response, {
        items: [{
          analysis_id: analysis.analysis_id,
          player_name: analysis.player_name,
          created_at: '2026-01-01T00:00:00Z',
          summary: analysis.summary,
          configuration_snapshot: { label: '浏览器测试配置', source_types: ['malody'] },
        }],
        total: 1,
        limit: Number(requestUrl.searchParams.get('limit') || 20),
        offset: Number(requestUrl.searchParams.get('offset') || 0),
      });
    }
    if (requestUrl.pathname === `/api/analyses/${analysis.analysis_id}`) return sendJson(response, analysis);
    if (requestUrl.pathname === `/api/analyses/${analysis.analysis_id}/flow`) return sendJson(response, savedFlow);
    if (requestUrl.pathname === `/api/analyses/${analysis.analysis_id}/replays/${flowReplayRef}/flow`) return sendJson(response, replayFlowDetail);
    if (requestUrl.pathname === `/api/analyses/${analysis.analysis_id}/segments`) {
      segmentPageRequestCount += 1;
      const params = requestUrl.searchParams;
      const sortBy = params.get('sort_by') || 'score';
      const direction = params.get('sort_direction') === 'asc' ? 1 : -1;
      let filtered = segments.filter((segment) => segment.accuracy >= Number(params.get('min_accuracy') || 0));
      const scope = params.get('scope');
      const level = params.get('level');
      const dimensionId = params.get('dimension_id');
      const durationClass = params.get('duration_class');
      const windowMs = Number(params.get('window_ms') || 0);
      const query = (params.get('q') || '').toLowerCase();
      if (scope) filtered = filtered.filter((segment) => segment.scope === scope);
      if (level) filtered = filtered.filter((segment) => segment.dimension_level === level);
      if (dimensionId) filtered = filtered.filter((segment) => segment.dimension_id === dimensionId || segment.parent_id === dimensionId);
      if (durationClass) filtered = filtered.filter((segment) => segment.duration_class === durationClass);
      if (windowMs) filtered = filtered.filter((segment) => segment.window_ms === windowMs);
      if (query) filtered = filtered.filter((segment) => `${segment.category} ${segment.replay_name} ${segment.chart_name} ${segment.dimension_id || ''}`.toLowerCase().includes(query));
      filtered.sort((left, right) => {
        const first = left[sortBy];
        const second = right[sortBy];
        return (typeof first === 'number' && typeof second === 'number'
          ? first - second
          : String(first ?? '').localeCompare(String(second ?? ''), 'zh-CN')) * direction;
      });
      const offset = Number(params.get('offset') || 0);
      const limit = Number(params.get('limit') || 200);
      return sendJson(response, {
        items: filtered.slice(offset, offset + limit),
        total: filtered.length,
        offset,
        limit,
      });
    }
    if (requestUrl.pathname === `/api/analyses/${analysis.analysis_id}/segment-chart-data`) {
      segmentChartDataRequestCount += 1;
      const params = requestUrl.searchParams;
      const scope = params.get('scope');
      const level = params.get('level');
      const dimensionId = params.get('dimension_id');
      const windowMs = Number(params.get('window_ms') || 0);
      const minAccuracy = Number(params.get('min_accuracy') || 0);
      const filtered = segments.filter((segment) => (!scope || segment.scope === scope)
        && (!level || segment.dimension_level === level)
        && (!dimensionId || segment.dimension_id === dimensionId || segment.parent_id === dimensionId)
        && (!windowMs || segment.window_ms === windowMs));
      const passing = filtered.filter((segment) => segment.accuracy >= minAccuracy);
      const replayCount = new Set(passing.map((segment) => segment.replay_id)).size;
      const chartCount = new Set(passing.map((segment) => segment.chart_hash)).size;
      const selectedCount = passing.filter((segment) => segment.selected_for_budgets.includes('regular')).length;
      const weightedAccuracy = passing.reduce((sum, segment) => sum + segment.accuracy * segment.duration_seconds, 0);
      const durationSeconds = passing.reduce((sum, segment) => sum + segment.duration_seconds, 0);
      return sendJson(response, {
        analysis_id: analysis.analysis_id,
        total_count: filtered.length,
        candidate_count: filtered.length,
        replay_count: replayCount,
        chart_count: chartCount,
        selected_count: selectedCount,
        stats_by_duration: [{
          duration_class: 'regular',
          candidate_count: filtered.length,
          sample_count: passing.length,
          selected_count: selectedCount,
          replay_count: replayCount,
          chart_count: chartCount,
        }],
        heatmap: [{
          dimension_id: 'rc-stream',
          duration_class: 'regular',
          weighted_accuracy: durationSeconds ? weightedAccuracy / durationSeconds : 0,
          duration_seconds: durationSeconds,
          sample_count: passing.length,
        }],
        scatter_bins: passing.length ? [{
          scope: 'RC',
          duration_class: 'regular',
          difficulty_center: passing.reduce((sum, segment) => sum + segment.difficulty, 0) / passing.length,
          accuracy_center: weightedAccuracy / durationSeconds,
          sample_count: passing.length,
          duration_seconds: durationSeconds,
        }] : [],
      });
    }

    const relativePath = decodeURIComponent(requestUrl.pathname).replace(/^\/+/, '');
    let filePath = resolve(distributionRoot, relativePath || 'index.html');
    if (filePath !== distributionRoot && !filePath.startsWith(`${distributionRoot}${sep}`)) {
      response.writeHead(403);
      response.end();
      return;
    }
    if (!existsSync(filePath) || !extname(filePath)) filePath = join(distributionRoot, 'index.html');
    try {
      const contents = await readFile(filePath);
      const contentType = extname(filePath) === '.js'
        ? 'text/javascript; charset=utf-8'
        : extname(filePath) === '.css'
          ? 'text/css; charset=utf-8'
          : 'text/html; charset=utf-8';
      response.writeHead(200, { 'Content-Type': contentType });
      response.end(contents);
    } catch {
      response.writeHead(404);
      response.end();
    }
  });
}

class DevToolsClient {
  constructor(socket) {
    this.socket = socket;
    this.sequence = 0;
    this.pending = new Map();
    socket.addEventListener('message', (event) => {
      const response = JSON.parse(event.data);
      const pending = this.pending.get(response.id);
      if (!pending) return;
      this.pending.delete(response.id);
      if (response.error) pending.reject(new Error(response.error.message));
      else pending.resolve(response.result || {});
    });
  }

  send(method, params = {}) {
    const id = ++this.sequence;
    return new Promise((resolvePromise, rejectPromise) => {
      const timeout = setTimeout(() => {
        this.pending.delete(id);
        rejectPromise(new Error(`DevTools request timed out: ${method}`));
      }, 10000);
      this.pending.set(id, {
        resolve: (value) => {
          clearTimeout(timeout);
          resolvePromise(value);
        },
        reject: (error) => {
          clearTimeout(timeout);
          rejectPromise(error);
        },
      });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }

  async evaluate(expression) {
    const response = await this.send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (response.exceptionDetails) {
      throw new Error(
        response.exceptionDetails.exception?.description
        || response.exceptionDetails.text
        || 'Browser evaluation failed.',
      );
    }
    return response.result?.value;
  }

  async captureScreenshot(path) {
    const result = await this.send('Page.captureScreenshot', {
      format: 'png',
      captureBeyondViewport: true,
      fromSurface: true,
    });
    await writeFile(path, Buffer.from(result.data, 'base64'));
  }
}

const wait = (milliseconds) => new Promise((resolvePromise) => setTimeout(resolvePromise, milliseconds));

async function waitFor(condition, description, timeoutMs = 15000) {
  const start = Date.now();
  let lastValue;
  while (Date.now() - start < timeoutMs) {
    lastValue = await condition();
    if (lastValue) return lastValue;
    await wait(100);
  }
  throw new Error(`Timed out waiting for ${description}; last value: ${String(lastValue)}`);
}

async function stopBrowserTree(browser) {
  if (browser.exitCode !== null) return;
  if (process.platform === 'win32') {
    await new Promise((resolvePromise) => {
      const killer = spawn('taskkill', ['/PID', String(browser.pid), '/T', '/F'], {
        stdio: 'ignore',
        windowsHide: true,
      });
      killer.once('error', resolvePromise);
      killer.once('exit', resolvePromise);
    });
  } else {
    browser.kill('SIGTERM');
  }
  await Promise.race([
    new Promise((resolvePromise) => browser.once('exit', resolvePromise)),
    wait(3000),
  ]);
}

function clickButtonByText(expressionText) {
  return `(() => {
    const button = [...document.querySelectorAll('button')]
      .find((candidate) => candidate.textContent.replace(/\\s+/g, ' ').trim() === ${JSON.stringify(expressionText)});
    if (!button) return false;
    button.click();
    return true;
  })()`;
}

test('result explorer keeps raw fragment charts fusion-independent and handles large results', {
  skip: !browserPath || !existsSync(join(distributionRoot, 'index.html')),
}, async () => {
  const server = createMockServer();
  await new Promise((resolvePromise, rejectPromise) => {
    server.once('error', rejectPromise);
    server.listen(0, '127.0.0.1', resolvePromise);
  });
  const address = server.address();
  assert.ok(address && typeof address === 'object');
  const screenshotDirectory = process.env.MVM_VISUAL_CAPTURE_DIR;
  if (screenshotDirectory) await mkdir(screenshotDirectory, { recursive: true });
  const capture = async (name) => {
    if (!screenshotDirectory) return;
    await devTools.captureScreenshot(join(screenshotDirectory, name));
  };
  const browserProfile = await mkdtemp(join(tmpdir(), 'malody-metrics-browser-'));
  const browser = spawn(browserPath, [
    '--headless=new',
    '--window-size=1440,1100',
    '--no-first-run',
    '--disable-gpu',
    '--disable-dev-shm-usage',
    '--no-sandbox',
    '--remote-allow-origins=*',
    '--remote-debugging-port=0',
    `--user-data-dir=${browserProfile}`,
    `http://127.0.0.1:${address.port}/`,
  ], { stdio: 'ignore', windowsHide: true });
  let devTools;
  try {
    const activePortPath = join(browserProfile, 'DevToolsActivePort');
    const devToolsPort = await waitFor(async () => {
      if (browser.exitCode !== null) throw new Error(`Browser exited with ${browser.exitCode}`);
      try {
        const contents = await readFile(activePortPath, 'utf8');
        return Number(contents.split(/\r?\n/, 1)[0]);
      } catch {
        return undefined;
      }
    }, 'headless browser DevTools endpoint');
    const targets = await waitFor(async () => {
      try {
        const response = await fetch(`http://127.0.0.1:${devToolsPort}/json/list`);
        const pages = await response.json();
        return pages.find((page) => page.type === 'page' && page.webSocketDebuggerUrl);
      } catch {
        return undefined;
      }
    }, 'browser page target');
    const socket = new WebSocket(targets.webSocketDebuggerUrl);
    await new Promise((resolvePromise, rejectPromise) => {
      socket.addEventListener('open', resolvePromise, { once: true });
      socket.addEventListener('error', rejectPromise, { once: true });
    });
    devTools = new DevToolsClient(socket);
    await devTools.send('Runtime.enable');
    await devTools.send('Page.enable');
    await waitFor(
      async () => (await devTools.evaluate("document.body?.innerText?.includes('扫描与分析') || false")),
      'application navigation',
    );
    await capture('desktop-overview.png');

    assert.equal(await devTools.evaluate(clickButtonByText('扫描与分析')), true);
    await waitFor(
      async () => (await devTools.evaluate("document.body.innerText.includes('开始扫描')")),
      'scan workspace',
    );
    await waitFor(
      async () => devTools.evaluate(
        "document.querySelector('#replay-dir')?.value === 'test-replays' && document.querySelector('#chart-dir')?.value === 'test-charts'",
      ),
      'persisted scan directories',
    );
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.scan-history-item strong')?.innerText === '旧有扫描任务'"),
      'existing scan in recent-scan history',
    );
    assert.match(
      await devTools.evaluate("document.querySelector('.scan-history-status')?.innerText || ''"),
      /68\.125%/,
      'scan history should display fractional progress',
    );
    const scanPostsBeforeHistoryResume = scanPostCount;
    const scanGetsBeforeHistoryResume = scanGetCount;
    assert.ok(scanHistoryGetCount > 0, 'recent scans should be loaded from GET /api/scans');
    assert.equal(await devTools.evaluate(clickButtonByText('继续查看')), true);
    await waitFor(
      async () => devTools.evaluate("document.querySelectorAll('.player-identity-option input').length > 0"),
      'restored existing scan from history',
    );
    assert.ok(scanGetCount > scanGetsBeforeHistoryResume, 'history recovery should fetch the existing scan');
    assert.equal(scanPostCount, scanPostsBeforeHistoryResume, 'opening a historical scan must not POST a new scan');

    assert.equal(await devTools.evaluate(clickButtonByText('开始扫描')), true);
    const scanState = await waitFor(
      async () => devTools.evaluate(`(() => {
        const playerOptions = document.querySelectorAll('.player-identity-option input').length;
        const taskError = document.querySelector('.inline-error')?.innerText || '';
        return playerOptions > 0 || taskError
          ? { playerOptions, taskError, tail: document.body.innerText.slice(-500) }
          : undefined;
      })()`),
      'completed isolated mock scan',
    );
    assert.ok(scanState.playerOptions > 0, JSON.stringify(scanState));
    assert.equal(await devTools.evaluate(`(() => {
      const input = document.querySelector('.player-identity-option input');
      if (!input) return false;
      input.click();
      return true;
    })()`), true);
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.player-identity-confirm input') !== null"),
      'selected player identity review',
    );
    assert.equal(await devTools.evaluate(`(() => {
      const input = document.querySelector('.player-identity-confirm input');
      if (!input) return false;
      input.click();
      return true;
    })()`), true);
    const scanPostsBeforeRefresh = scanPostCount;
    const scanGetsBeforeRefresh = scanGetCount;
    holdScanResponses = true;
    releaseHeldScan = false;
    assert.equal(await devTools.evaluate(clickButtonByText('开始扫描')), true);
    await waitFor(
      async () => scanGetCount > scanGetsBeforeRefresh,
      'active scan poll before page reload',
    );
    await waitFor(
      async () => devTools.evaluate(
        "document.querySelector('.task-progress-card .progress-heading b')?.textContent.trim() === '15.125%'",
      ),
      'active scan should display fractional progress',
    );
    const activeScanGetsBeforeReload = scanGetCount;
    await devTools.send('Page.reload');
    await waitFor(
      async () => scanGetCount > activeScanGetsBeforeReload
        && await devTools.evaluate("document.body?.innerText?.includes('扫描中…') === true"),
      'reattached scan after page reload',
    );
    assert.equal(scanPostCount, scanPostsBeforeRefresh + 1, 'refresh must reuse the active scan');
    releaseHeldScan = true;
    const restoredScanState = await waitFor(
      async () => devTools.evaluate(`(() => {
        const playerOptions = document.querySelectorAll('.player-identity-option input').length;
        return playerOptions > 0 ? playerOptions : undefined;
      })()`),
      'reconnected scan completion',
    );
    assert.ok(restoredScanState > 0);
    assert.equal(scanPostCount, scanPostsBeforeRefresh + 1, 'refresh must not submit another scan');
    holdScanResponses = false;
    await capture('desktop-scan.png');
    assert.equal(await devTools.evaluate(clickButtonByText('开始分析')), true);
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.result-workspace') !== null"),
      'completed isolated mock analysis',
    );
    assert.equal(segmentChartDataRequestCount, 0, 'radar view should not request full-result chart aggregation');
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.chart-meta-stats') !== null"),
      'radar chart metadata',
    );
    assert.match(
      await devTools.evaluate("document.querySelector('.chart-meta-stats')?.innerText || ''"),
      /— ACC 合格候选片段/,
      'unloaded aggregate counts should not be shown as zero',
    );
    await waitFor(
      async () => (await devTools.evaluate(`(() => {
        const group = [...document.querySelectorAll('.control-group')]
          .find((element) => element.firstElementChild?.textContent.trim() === '维度融合');
        return group?.querySelector('button.active')?.textContent.trim() === '拼接重算';
      })()`)),
      'saved recompute fusion selection',
    );
    await capture('desktop-result-radar.png');

    assert.match(
      await devTools.evaluate("document.querySelector('.coverage-alert')?.innerText || ''"),
      /有效数据不足.*仍显示估值/s,
      'below-90% coverage should warn while keeping the estimates visible',
    );
    assert.doesNotMatch(
      await devTools.evaluate("document.querySelector('.summary-grid .summary-card .summary-value')?.textContent.trim() || ''"),
      /^—/,
      'low coverage must not suppress the RC estimate',
    );
    assert.match(
      await devTools.evaluate("document.querySelector('.radar-axis-picker summary')?.innerText || ''"),
      /14\/14 个已选/,
      'the fixture should expose all 14 radar dimensions',
    );
    assert.equal(await devTools.evaluate(`(() => {
      const picker = document.querySelector('.radar-axis-picker summary');
      if (!picker) return false;
      picker.click();
      const checkbox = [...document.querySelectorAll('.radar-axis-options label')]
        .find((label) => label.innerText.includes('RC 测试类 12'))
        ?.querySelector('input[type="checkbox"]');
      if (!checkbox) return false;
      checkbox.click();
      return true;
    })()`), true);
    await waitFor(
      async () => devTools.evaluate("document.querySelector('[data-testid=\"radar-axis-count\"]')?.innerText === '13/14 个已选'"),
      'radar axis selection',
    );

    let chartMeta = await devTools.evaluate("document.querySelector('.chart-meta-stats')?.innerText || ''");
    assert.match(chartMeta, /4,000 ACC 合格候选片段/);
    assert.match(chartMeta, /8 低于分析 ACC 门槛/);
    assert.match(chartMeta, /3 ACC 无法计算/);
    const recomputedDimensionScore = await devTools.evaluate(
      "document.querySelector('.summary-grid .summary-card .summary-value')?.textContent.trim() || ''",
    );
    assert.match(recomputedDimensionScore, /^7\.60/);

    assert.equal(await devTools.evaluate(clickButtonByText('难度–ACC')), true);
    await waitFor(
      async () => segmentChartDataRequestCount === 1,
      'scatter chart aggregation request',
    );
    await waitFor(
      async () => (await devTools.evaluate("document.querySelector('.chart-render canvas') !== null")),
      'scatter chart rendering',
    );
    await capture('desktop-result-scatter.png');
    assert.equal(await devTools.evaluate(clickButtonByText('类别热图')), true);
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.chart-panel-title')?.innerText.includes('类别 × 时长 × ACC 热图')"),
      'heatmap rendering from reused aggregate',
    );
    assert.equal(segmentChartDataRequestCount, 1, 'switching to heatmap should reuse the scatter aggregation');
    assert.equal(await devTools.evaluate("document.querySelector('.chart-render canvas') !== null"), true);
    assert.equal(await devTools.evaluate(clickButtonByText('难度–ACC')), true);
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.chart-panel-title')?.innerText.includes('难度 – ACC 片段分布')"),
      'scatter rendering from reused aggregate',
    );
    assert.equal(segmentChartDataRequestCount, 1, 'switching back should reuse the heatmap aggregation');
    assert.equal(await devTools.evaluate("document.querySelector('.chart-render canvas') !== null"), true);
    const scatterMetaBeforeFusionChange = await devTools.evaluate("document.querySelector('.chart-meta-stats')?.innerText || ''");
    assert.equal(await devTools.evaluate(clickButtonByText('并列比较')), true);
    await waitFor(
      async () => (await devTools.evaluate("document.body.innerText.includes('并列比较仅用于雷达、排行与分组柱状')")),
      'dimension-only fusion comparison explanation',
    );
    const weightedDimensionScore = await devTools.evaluate(
      "document.querySelector('.summary-grid .summary-card .summary-value')?.textContent.trim() || ''",
    );
    assert.match(weightedDimensionScore, /^7\.80/);
    assert.notEqual(weightedDimensionScore, recomputedDimensionScore);
    const scatterMetaAfterFusionChange = await devTools.evaluate("document.querySelector('.chart-meta-stats')?.innerText || ''");
    assert.equal(scatterMetaAfterFusionChange, scatterMetaBeforeFusionChange);
    assert.equal(await devTools.evaluate("document.querySelector('.chart-render canvas') !== null"), true);

    assert.equal(await devTools.evaluate(clickButtonByText('横向排行')), true);
    await wait(100);
    assert.equal(segmentChartDataRequestCount, 1, 'ranking view should not request full-result chart aggregation');
    await waitFor(
      async () => devTools.evaluate(`(() => {
        const canvas = document.querySelector('.chart-render canvas');
        return document.querySelector('.chart-panel-title')?.innerText.includes('能力维度排行')
          && canvas?.width > 0 && canvas?.height > 0;
      })()`),
      'rendered horizontal ranking chart',
    );
    const rankCanvas = await devTools.evaluate(`(() => {
      const canvas = document.querySelector('.chart-render canvas');
      return canvas?.toDataURL() || '';
    })()`);
    const chartRect = await devTools.evaluate(`(() => {
      const rect = document.querySelector('.chart-render canvas')?.getBoundingClientRect();
      return rect ? { x: rect.x, y: rect.y, width: rect.width, height: rect.height } : undefined;
    })()`);
    assert.ok(chartRect?.width > 0 && chartRect?.height > 0, 'ranking chart must have an interactive canvas');
    await devTools.send('Input.dispatchMouseEvent', {
      type: 'mouseWheel',
      x: chartRect.x + chartRect.width / 2,
      y: chartRect.y + chartRect.height / 2,
      deltaY: -360,
      deltaX: 0,
    });
    await waitFor(
      async () => devTools.evaluate(`(() => {
        const canvas = document.querySelector('.chart-render canvas');
        return canvas && canvas.toDataURL() !== ${JSON.stringify(rankCanvas)};
      })()`),
      'visible chart change after interactive data zoom',
    );

    assert.equal(await devTools.evaluate(clickButtonByText('分组柱状')), true);
    await wait(100);
    assert.equal(segmentChartDataRequestCount, 1, 'column view should not request full-result chart aggregation');
    await waitFor(
      async () => devTools.evaluate(`(() => {
        const canvas = document.querySelector('.chart-render canvas');
        return document.querySelector('.chart-panel-title')?.innerText.includes('时长类型对比')
          && canvas?.width > 0 && canvas?.height > 0;
      })()`),
      'rendered grouped-column chart',
    );

    assert.equal(await devTools.evaluate(clickButtonByText('类别热图')), true);
    await waitFor(
      async () => segmentChartDataRequestCount === 2,
      'heatmap aggregation request',
    );
    await waitFor(
      async () => (await devTools.evaluate("document.querySelector('.chart-render canvas') !== null")),
      'ACC heatmap rendering',
    );
    assert.match(
      await devTools.evaluate("document.querySelector('.chart-panel-title small')?.textContent || ''"),
      /时长加权均值.*融合方式无关/,
    );

    assert.equal(await devTools.evaluate(clickButtonByText('片段明细')), true);
    await waitFor(
      async () => (await devTools.evaluate("document.querySelector('.segment-table tbody') !== null")),
      'fragment table',
    );
    await capture('desktop-result-table.png');
    const tableRowCount = await devTools.evaluate(
      "document.querySelectorAll('.segment-table tbody tr:not(.virtual-spacer)').length",
    );
    assert.ok(tableRowCount <= 20, `virtualized table rendered ${tableRowCount} rows at once`);
    assert.match(
      await devTools.evaluate("document.querySelector('.segment-load-more')?.innerText || ''"),
      /4,000 条 · 第 1 \/ 25 页/,
      'Best List should hold a bounded page instead of accumulating every result',
    );
    assert.match(
      await devTools.evaluate("document.querySelector('.segment-table thead')?.innerText || ''"),
      /片段值 D × ACC/,
    );
    const segmentScoreBeforeFusionChange = await devTools.evaluate(
      "document.querySelector('.segment-table tbody tr:not(.virtual-spacer) td:nth-child(5)')?.innerText || ''",
    );
    assert.equal(await devTools.evaluate(clickButtonByText('拼接重算')), true);
    assert.equal(await devTools.evaluate(
      "document.querySelector('.segment-table tbody tr:not(.virtual-spacer) td:nth-child(5)')?.innerText || ''",
    ), segmentScoreBeforeFusionChange);

    const sliderUpdated = await devTools.evaluate(`(() => {
      const input = document.querySelector('#acc-filter');
      if (!input) return false;
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
      setter.call(input, '95');
      input.dispatchEvent(new Event('input', { bubbles: true }));
      return true;
    })()`);
    assert.equal(sliderUpdated, true);
    await waitFor(
      async () => (await devTools.evaluate("document.querySelector('.chart-meta-stats')?.innerText.includes('3,000 ACC 合格候选片段')")),
      'ACC filtering and live sample counts',
    );
    chartMeta = await devTools.evaluate("document.querySelector('.chart-meta-stats')?.innerText || ''");
    assert.match(chartMeta, /1,000 因当前 ACC 筛选隐藏/);

    const initialTopRow = await devTools.evaluate(
      "document.querySelector('.segment-table tbody tr:not(.virtual-spacer) .table-file-cell')?.textContent || ''",
    );
    assert.equal(await devTools.evaluate(clickButtonByText('时长')), true);
    await wait(50);
    const sortedTopRow = await devTools.evaluate(
      "document.querySelector('.segment-table tbody tr:not(.virtual-spacer) .table-file-cell')?.textContent || ''",
    );
    assert.notEqual(sortedTopRow, initialTopRow, 'sorting by duration should change the visible leading row');

    const searchUpdated = await devTools.evaluate(`(() => {
      const input = document.querySelector('.segment-table-wrap .table-toolbar input');
      if (!input) return false;
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
      setter.call(input, 'UniqueNeedleChart');
      input.dispatchEvent(new Event('input', { bubbles: true }));
      return true;
    })()`);
    assert.equal(searchUpdated, true);
    await waitFor(
      async () => (await devTools.evaluate("document.querySelectorAll('.segment-table tbody tr:not(.virtual-spacer)').length === 1")),
      'large-table search filtering',
    );
    assert.match(
      await devTools.evaluate("document.querySelector('.segment-table tbody tr:not(.virtual-spacer)')?.textContent || ''"),
      /UniqueNeedleChart/,
    );

    assert.equal(await devTools.evaluate(clickButtonByText('模块与参数')), true);
    await waitFor(
      async () => (await devTools.evaluate("document.body.innerText.includes('选择分析模块')")),
      'module settings page',
    );
    const joinedOdChoice = await devTools.evaluate(`(() => {
      const group = [...document.querySelectorAll('.control-group')]
        .find((element) => element.firstElementChild?.textContent.trim() === '拼接重算 OD 聚合');
      return {
        group: Boolean(group),
        active: group?.querySelector('button.active')?.textContent.trim(),
      };
    })()`);
    assert.deepEqual(joinedOdChoice, { group: true, active: '按可评分 note 数' });
    assert.equal(await devTools.evaluate(clickButtonByText('按片段时长')), true);
    assert.equal(await devTools.evaluate(clickButtonByText('保存全部设置')), true);
    await waitFor(
      async () => savedSettingsPayload?.parameters?.joined_od_weight_by === 'duration',
      'joined OD weighting configuration save',
    );
    await capture('desktop-modules.png');
    assert.equal(await devTools.evaluate(clickButtonByText('分析历史')), true);
    await waitFor(
      async () => (await devTools.evaluate(
        "document.body.innerText.includes('已保存的分析') && document.querySelector('.history-card strong')?.innerText === 'Browser Test Player'",
      )),
      'analysis history page',
    );
    assert.ok(analysisHistoryGetCount > 0, 'analysis history should be loaded from GET /api/analyses');
    await capture('desktop-history.png');

    if (screenshotDirectory) {
      for (const [name, width, height, pageLabel, expectedText, fileName] of [
        ['mobile-360-modules', 360, 800, '模块与参数', '选择分析模块', 'mobile-360-modules.png'],
        ['mobile-390-scan', 390, 844, '扫描与分析', '选择本地数据目录', 'mobile-390-scan.png'],
        ['mobile-390-result', 390, 844, '能力总览', 'Browser Test Player', 'mobile-390-result.png'],
      ]) {
        await devTools.send('Emulation.setDeviceMetricsOverride', {
          width,
          height,
          deviceScaleFactor: 1,
          mobile: true,
        });
        await wait(100);
        assert.equal(await devTools.evaluate(clickButtonByText(pageLabel)), true, name);
        await waitFor(
          async () => (await devTools.evaluate(`document.body.innerText.includes(${JSON.stringify(expectedText)})`)),
          `${name} responsive page`,
        );
        await capture(fileName);
      }
      await devTools.send('Emulation.clearDeviceMetricsOverride');
      assert.equal(await devTools.evaluate(clickButtonByText('片段明细')), true);
      await waitFor(
        async () => (await devTools.evaluate("document.querySelector('.segment-table-wrap .table-toolbar input') !== null")),
        'restored result table after responsive screenshots',
      );
    }

  } finally {
    if (devTools?.socket.readyState === WebSocket.OPEN) devTools.socket.close();
    await stopBrowserTree(browser);
    await new Promise((resolvePromise) => server.close(resolvePromise));
    for (let attempt = 0; attempt < 20; attempt += 1) {
      try {
        await rm(browserProfile, { recursive: true, force: true });
        break;
      } catch (error) {
        if (error.code !== 'EBUSY') throw error;
        await wait(250);
      }
    }
  }
});

test('saved analysis opens a populated Best List without chart aggregation', {
  skip: !browserPath || !existsSync(join(distributionRoot, 'index.html')),
}, async () => {
  segmentPageRequestCount = 0;
  segmentChartDataRequestCount = 0;
  const server = createMockServer();
  await new Promise((resolvePromise, rejectPromise) => {
    server.once('error', rejectPromise);
    server.listen(0, '127.0.0.1', resolvePromise);
  });
  const address = server.address();
  assert.ok(address && typeof address === 'object');
  const browserProfile = await mkdtemp(join(tmpdir(), 'malody-metrics-best-list-'));
  const browser = spawn(browserPath, [
    '--headless=new',
    '--window-size=1440,1000',
    '--no-first-run',
    '--disable-gpu',
    '--disable-dev-shm-usage',
    '--no-sandbox',
    '--remote-allow-origins=*',
    '--remote-debugging-port=0',
    `--user-data-dir=${browserProfile}`,
    `http://127.0.0.1:${address.port}/`,
  ], { stdio: 'ignore', windowsHide: true });
  let devTools;
  try {
    const activePortPath = join(browserProfile, 'DevToolsActivePort');
    const devToolsPort = await waitFor(async () => {
      if (browser.exitCode !== null) throw new Error(`Browser exited with ${browser.exitCode}`);
      try {
        const contents = await readFile(activePortPath, 'utf8');
        return Number(contents.split(/\r?\n/, 1)[0]);
      } catch {
        return undefined;
      }
    }, 'Best List browser DevTools endpoint');
    const targets = await waitFor(async () => {
      try {
        const response = await fetch(`http://127.0.0.1:${devToolsPort}/json/list`);
        const pages = await response.json();
        return pages.find((page) => page.type === 'page' && page.webSocketDebuggerUrl);
      } catch {
        return undefined;
      }
    }, 'Best List browser page target');
    const socket = new WebSocket(targets.webSocketDebuggerUrl);
    await new Promise((resolvePromise, rejectPromise) => {
      socket.addEventListener('open', resolvePromise, { once: true });
      socket.addEventListener('error', rejectPromise, { once: true });
    });
    devTools = new DevToolsClient(socket);
    await devTools.send('Runtime.enable');
    await devTools.send('Page.enable');
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.nav-item') !== null"),
      'Best List application shell',
    );
    assert.equal(await devTools.evaluate(clickButtonByText('分析历史')), true);
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.history-card .history-open') !== null"),
      'saved analysis history card',
    );
    assert.equal(await devTools.evaluate(clickButtonByText('打开结果')), true);
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.result-workspace') !== null"),
      'saved analysis result view',
    );
    assert.equal(await devTools.evaluate(clickButtonByText('Best List')), true);
    const bestList = await waitFor(
      async () => devTools.evaluate(`(() => {
        const rows = [...document.querySelectorAll('.segment-table tbody tr:not(.virtual-spacer)')];
        return rows.length ? {
          count: rows.length,
          first: rows[0].innerText,
          indicator: document.querySelector('.chart-data-indicator')?.innerText || '',
          loading: !![...document.querySelectorAll('.chart-loading')].find((element) => element.innerText.includes('读取片段列表')),
          empty: !!document.querySelector('.segment-explorer-empty'),
        } : undefined;
      })()`),
      'rendered Best List rows',
    );
    assert.ok(bestList.count > 0);
    assert.match(bestList.first, /Replay-/);
    assert.doesNotMatch(bestList.indicator, /正在读取/);
    assert.equal(bestList.loading, false);
    assert.equal(bestList.empty, false);
    assert.ok(segmentPageRequestCount > 0, 'Best List should request the segment page');
    assert.equal(segmentChartDataRequestCount, 0, 'Best List should not request chart aggregation');

    assert.equal(await devTools.evaluate(`(() => {
      const input = document.querySelector('.segment-list-toolbar input');
      if (!input) return false;
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
      setter.call(input, 'rc-stream');
      input.dispatchEvent(new Event('input', { bubbles: true }));
      return true;
    })()`), true);
    const dimensionSearch = await waitFor(
      async () => devTools.evaluate(`(() => {
        const input = document.querySelector('.segment-list-toolbar input');
        const rows = [...document.querySelectorAll('.segment-table tbody tr:not(.virtual-spacer)')];
        return input?.value === 'rc-stream' && rows.length
          ? { count: rows.length, text: rows.map((row) => row.innerText).join(' ') }
          : undefined;
      })()`),
      'dimension-id search rows',
    );
    assert.ok(dimensionSearch.count > 0);
    assert.doesNotMatch(dimensionSearch.text, /Jacks/);
    assert.ok(segmentPageRequestCount > 1, 'dimension-id search should request a filtered page');
  } finally {
    if (devTools?.socket.readyState === WebSocket.OPEN) devTools.socket.close();
    await stopBrowserTree(browser);
    await new Promise((resolvePromise) => server.close(resolvePromise));
    for (let attempt = 0; attempt < 20; attempt += 1) {
      try {
        await rm(browserProfile, { recursive: true, force: true });
        break;
      } catch (error) {
        if (error.code !== 'EBUSY') throw error;
        await wait(250);
      }
    }
  }
});

test('saved analysis visualizes replay processing stages and recorded values', {
  skip: !browserPath || !existsSync(join(distributionRoot, 'index.html')),
}, async () => {
  const server = createMockServer();
  await new Promise((resolvePromise, rejectPromise) => {
    server.once('error', rejectPromise);
    server.listen(0, '127.0.0.1', resolvePromise);
  });
  const address = server.address();
  assert.ok(address && typeof address === 'object');
  const screenshotDirectory = process.env.MVM_VISUAL_CAPTURE_DIR;
  if (screenshotDirectory) await mkdir(screenshotDirectory, { recursive: true });
  const browserProfile = await mkdtemp(join(tmpdir(), 'malody-metrics-flow-'));
  const browser = spawn(browserPath, [
    '--headless=new',
    '--window-size=1440,1000',
    '--no-first-run',
    '--disable-gpu',
    '--disable-dev-shm-usage',
    '--no-sandbox',
    '--remote-allow-origins=*',
    '--remote-debugging-port=0',
    `--user-data-dir=${browserProfile}`,
    `http://127.0.0.1:${address.port}/`,
  ], { stdio: 'ignore', windowsHide: true });
  let devTools;
  try {
    const activePortPath = join(browserProfile, 'DevToolsActivePort');
    const devToolsPort = await waitFor(async () => {
      if (browser.exitCode !== null) throw new Error(`Browser exited with ${browser.exitCode}`);
      try {
        const contents = await readFile(activePortPath, 'utf8');
        return Number(contents.split(/\r?\n/, 1)[0]);
      } catch {
        return undefined;
      }
    }, 'processing flow browser DevTools endpoint');
    const targets = await waitFor(async () => {
      try {
        const response = await fetch(`http://127.0.0.1:${devToolsPort}/json/list`);
        const pages = await response.json();
        return pages.find((page) => page.type === 'page' && page.webSocketDebuggerUrl);
      } catch {
        return undefined;
      }
    }, 'processing flow browser page target');
    const socket = new WebSocket(targets.webSocketDebuggerUrl);
    await new Promise((resolvePromise, rejectPromise) => {
      socket.addEventListener('open', resolvePromise, { once: true });
      socket.addEventListener('error', rejectPromise, { once: true });
    });
    devTools = new DevToolsClient(socket);
    await devTools.send('Runtime.enable');
    await devTools.send('Page.enable');
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.nav-item') !== null"),
      'processing flow application shell',
    );
    assert.equal(await devTools.evaluate(clickButtonByText('分析历史')), true);
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.history-card .history-open') !== null"),
      'saved analysis for processing flow',
    );
    assert.equal(await devTools.evaluate(clickButtonByText('打开结果')), true);
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.result-workspace') !== null"),
      'saved analysis result for processing flow',
    );
    assert.equal(await devTools.evaluate(clickButtonByText('加工流程')), true);
    await waitFor(
      async () => devTools.evaluate("document.querySelector('.analysis-flow-workspace .flow-replay-table tbody tr button') !== null"),
      'saved per-replay flow list',
    );
    assert.equal(await devTools.evaluate(clickButtonByText('查看过程')), true);
    const flow = await waitFor(
      async () => devTools.evaluate(`(() => {
        const rail = document.querySelector('.replay-stage-rail');
        const tabs = [...document.querySelectorAll('.replay-stage-tab strong')].map((item) => item.innerText);
        const selected = document.querySelector('.replay-stage-selected');
        const raw = selected?.querySelector('.flow-raw pre')?.innerText || '';
        return rail && selected ? {
          tabs,
          selected: selected.querySelector('h3')?.innerText || '',
          status: selected.querySelector('.replay-stage-state')?.innerText || '',
          raw,
          chart: !!selected.querySelector('.replay-stage-chart'),
        } : undefined;
      })()`),
      'graphical replay stage rail',
    );
    assert.ok(flow.tabs.length >= 8, JSON.stringify(flow.tabs));
    assert.match(flow.tabs.join(' '), /谱面解析.*回放解析.*Mod.*对齐/);
    assert.equal(flow.selected, '谱面解析');
    assert.equal(flow.status, '已记录');
    assert.equal(flow.chart, true);
    if (screenshotDirectory) await devTools.captureScreenshot(join(screenshotDirectory, 'replay-processing-flow.png'));
    const rawSnapshot = await devTools.evaluate(`(() => {
      const details = document.querySelector('.replay-stage-selected .flow-raw');
      details?.querySelector('summary')?.click();
      return details?.querySelector('pre')?.innerText || '';
    })()`);
    assert.match(rawSnapshot, /note_count/);
  } finally {
    if (devTools?.socket.readyState === WebSocket.OPEN) devTools.socket.close();
    await stopBrowserTree(browser);
    await new Promise((resolvePromise) => server.close(resolvePromise));
    for (let attempt = 0; attempt < 20; attempt += 1) {
      try {
        await rm(browserProfile, { recursive: true, force: true });
        break;
      } catch (error) {
        if (error.code !== 'EBUSY') throw error;
        await wait(250);
      }
    }
  }
});
