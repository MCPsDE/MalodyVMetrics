import ReactECharts from 'echarts-for-react/lib/core';
import * as echarts from 'echarts/core';
import {
  BarChart,
  HeatmapChart,
  RadarChart,
  ScatterChart,
} from 'echarts/charts';
import {
  DataZoomComponent,
  AriaComponent,
  GridComponent,
  LegendComponent,
  RadarComponent,
  TooltipComponent,
  VisualMapComponent,
} from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import type { CSSProperties } from 'react';
import { useMemo } from 'react';
import { terminalChartOption } from './chartTheme';
import { useAppearance } from './appearance';

echarts.use([
  BarChart,
  HeatmapChart,
  RadarChart,
  ScatterChart,
  DataZoomComponent,
  AriaComponent,
  GridComponent,
  LegendComponent,
  RadarComponent,
  TooltipComponent,
  VisualMapComponent,
  CanvasRenderer,
]);

export default function EChart({ option, height }: { option: object; height: number }) {
  const [mode] = useAppearance();
  const themedOption = useMemo(() => terminalChartOption(option, mode), [option, mode]);
  return (
    <ReactECharts
      echarts={echarts}
      option={themedOption}
      style={{ height } satisfies CSSProperties}
      notMerge
      lazyUpdate
    />
  );
}
