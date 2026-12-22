import type { Appearance } from './appearance';

type Palette = {
  surface: string;
  inset: string;
  line: string;
  grid: string;
  text: string;
  muted: string;
  primary: string;
  secondary: string;
  middle: string;
  tertiary: string;
  quaternary: string;
  primaryArea: string;
  secondaryArea: string;
  heatLow: string;
  heatLowerMid: string;
  heatUpperMid: string;
  heatHigherMid: string;
  heatHigh: string;
  onLight: string;
  onDark: string;
};

const PALETTES: Record<Appearance, Palette> = {
  dark: {
    surface: '#1a2a3c', inset: '#293b50', line: '#8096aa', grid: '#34495e',
    text: '#e5edf6', muted: '#b6c5d5',
    primary: '#8ab8df', secondary: '#91c7bd', middle: '#6799bf',
    tertiary: '#557c9c', quaternary: '#c4def2',
    primaryArea: 'rgba(138,184,223,.18)', secondaryArea: 'rgba(145,199,189,.15)',
    heatLow: '#172b3e', heatLowerMid: '#20394f', heatUpperMid: '#2a4860',
    heatHigherMid: '#365b77', heatHigh: '#467392',
    onLight: '#20364c', onDark: '#e5edf6',
  },
  light: {
    surface: '#f5f8fb', inset: '#dce6ef', line: '#8095a8', grid: '#cfdae4',
    text: '#20364c', muted: '#536a80',
    primary: '#315f87', secondary: '#3f7777', middle: '#537d9f',
    tertiary: '#3d617e', quaternary: '#718ba2',
    primaryArea: 'rgba(49,95,135,.16)', secondaryArea: 'rgba(63,119,119,.12)',
    heatLow: '#e9f0f5', heatLowerMid: '#d9e5ed', heatUpperMid: '#c2d4e1',
    heatHigherMid: '#9fbacf', heatHigh: '#7899b4',
    onLight: '#20364c', onDark: '#e5edf6',
  },
};

const ROLE_COLORS: Record<string, keyof Palette> = {
  '#fff': 'surface', '#ffffff': 'surface', '#f8f9fc': 'inset', '#f8fafc': 'inset',
  '#f2f7fc': 'inset', '#e7eff7': 'inset', '#d6e4f1': 'heatLowerMid',
  '#c1d5e7': 'heatUpperMid', '#a9c4dd': 'heatHigherMid', '#8faecb': 'heatHigh',
  '#233950': 'onLight',
  '#f5f7fb': 'inset', '#f8faff': 'inset', '#f7f9fc': 'inset', '#f0f2f8': 'inset',
  '#fff1e8': 'heatLow', '#f0c5a5': 'heatLowerMid', '#c7c9ed': 'heatUpperMid',
  '#78bfb1': 'heatHigherMid', '#368c78': 'heatHigh', '#eff1f6': 'grid', '#172137': 'surface',
  '#526b87': 'line',
  '#386da4': 'primary', '#54779b': 'secondary', '#829fbe': 'middle', '#6e99c4': 'primary',
  '#8fcaf0': 'primary', '#83b9c7': 'secondary', '#79c9ff': 'primary', '#83ded1': 'secondary',
  '#286796': 'primary', '#4d7c8a': 'secondary', '#176d9f': 'primary', '#377e80': 'secondary',
  '#e7eaf1': 'line', '#e8ebf2': 'line', '#e5e9f2': 'line', '#e9edf4': 'line',
  '#eaedf3': 'line', '#dfe4ed': 'line', '#dfe4ef': 'line',
  '#65718a': 'muted', '#68738b': 'muted', '#78839a': 'muted', '#8a94a8': 'muted',
  '#7f8ba1': 'muted', '#8994ab': 'muted', '#58657d': 'muted', '#546078': 'muted',
  '#64748b': 'muted', '#536078': 'muted', '#59647c': 'muted', '#748098': 'muted',
  '#758098': 'muted', '#8791a4': 'muted', '#8993a8': 'muted', '#8a93a7': 'muted',
  '#716fe7': 'primary', '#7775e7': 'primary', '#6f75ed': 'primary', '#6f75e6': 'primary',
  '#4e58c5': 'secondary', '#7778de': 'primary', '#8b8cf0': 'middle',
  '#28ae92': 'secondary', '#2eaf91': 'secondary',
  'rgba(113,111,231,.14)': 'primaryArea',
  'rgba(113,111,231,.12)': 'primaryArea', 'rgba(40,174,146,.10)': 'secondaryArea',
};
const TEXT_CONTEXTS = new Set(['textStyle', 'axisLabel', 'axisName', 'nameTextStyle', 'label', 'detail', 'title']);

function recolor(value: unknown, palette: Palette, textContext = false, key = ''): unknown {
    if (typeof value === 'number' && key === 'fontSize') return value;
  if (typeof value === 'function' && key === 'color') {
    return function(this: unknown, ...arguments_: unknown[]) {
      return recolor(value.apply(this, arguments_), palette, textContext, key);
    };
  }
  if (typeof value === 'string') {
    if (key === 'fontFamily') return '"Segoe UI", "Microsoft YaHei", sans-serif';
    if (textContext && key === 'color') return palette.text;
    const role = ROLE_COLORS[value.toLowerCase()];
    return role ? palette[role] : value;
  }
  if (Array.isArray(value)) return value.map((item) => recolor(item, palette, textContext, key));
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value).map(([property, item]) => [
      property, recolor(item, palette, textContext || TEXT_CONTEXTS.has(property), property),
    ]));
  }
  return value;
}

export function terminalChartOption(option: object, appearance: Appearance): object {
  const palette = PALETTES[appearance];
  const result = recolor(option, palette) as Record<string, unknown>;
  const configuredAria = result.aria && typeof result.aria === 'object'
    ? result.aria as Record<string, unknown>
    : {};
  const configuredDecal = configuredAria.decal && typeof configuredAria.decal === 'object'
    ? configuredAria.decal as Record<string, unknown>
    : {};
  const series = Array.isArray(result.series)
    ? result.series.map((entry) => {
        if (!entry || typeof entry !== 'object' || (entry as Record<string, unknown>).type !== 'heatmap') return entry;
        const heatmapSeries = entry as Record<string, unknown>;
        const label = heatmapSeries.label && typeof heatmapSeries.label === 'object'
          ? heatmapSeries.label as Record<string, unknown>
          : {};
        return {
          ...heatmapSeries,
          label: {
            ...label,
            color: appearance === 'dark' ? palette.onDark : palette.onLight,
          },
        };
      })
    : result.series;
  return {
    ...result,
    series,
    darkMode: appearance === 'dark',
    aria: {
      ...configuredAria,
      enabled: true,
      decal: { ...configuredDecal, show: true },
    },
    backgroundColor: 'transparent',
    color: [palette.primary, palette.secondary, palette.middle, palette.tertiary, palette.quaternary],
    textStyle: {
      ...(result.textStyle as object ?? {}),
      fontFamily: '"Segoe UI", "Microsoft YaHei", sans-serif',
      color: palette.text, fontSize: 14,
    },
    tooltip: {
      ...(result.tooltip as object ?? {}),
      backgroundColor: palette.surface, borderWidth: 1, borderColor: palette.line,
      padding: [10, 14],
      textStyle: {
        color: palette.text, fontFamily: '"Segoe UI", "Microsoft YaHei", sans-serif',
        fontSize: 14, fontWeight: '500',
      },
      extraCssText: appearance === 'dark'
        ? 'border-radius:12px;box-shadow:0 12px 28px rgba(0,0,0,.34);'
        : 'border-radius:12px;box-shadow:0 12px 28px rgba(35,57,80,.16);',
    },
  };
}
