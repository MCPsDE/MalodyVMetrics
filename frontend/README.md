# MalodyV Metrics 前端

本目录包含本地 4K 玩家能力分析面板的 React + TypeScript + Vite 前端。页面通过同源 `/api` 调用本机后端；Vite 开发服务器将请求转发到 `http://127.0.0.1:8000`。
界面使用本机系统字体，不依赖远程字体服务。

## 启动

需要 Node.js 20.19+ 或 22.12+。

```powershell
cd frontend
npm install
npm run dev
```

先启动监听 `127.0.0.1:8000` 的后端，再访问 Vite 输出的本地地址。生产构建使用：

```powershell
npm run build
npm run preview
```

## 后端接口

前端使用以下路径：

- `GET /api/health`
- `GET /api/settings`、`PUT /api/settings`
- `GET /api/sources`（返回已检测到的 MalodyV / osu! 目录）
- `GET /api/modules`
- `POST /api/scans`，请求体为 `{ "replay_dir": "...", "chart_dir": "..." }`
- `GET /api/scans/{scan_id}`
- `POST /api/analyses`，请求体包含 `scan_id`、`player_key`、`parameters`、`module_selection`、`compare_fusion`
- `GET /api/jobs/{job_id}`
- `GET /api/analyses/{analysis_id}`

浏览器不使用 File System Access API，也不会弹出浏览器目录授权；扫描目录由后端读取。安装路径能被检测到时，可用“MalodyV”或“osu!mania”快捷按钮填入默认目录；也可在目录输入框中以分号列出多个回放/谱面目录。结果适配器识别 `dimensions`/`metrics`、`segments`/`fragments`、`summary`/`quality` 以及过滤原因字段。图表维度可提供 `values[时长][miss窗口][融合模式]`，例如 `values.regular["100"].weighted`。

## 示例预览

未连接后端时，首页提供空状态与显式的“查看界面示例”入口。示例数据会标注为预览数据，不会伪装成玩家真实分析结果。未识别的结果字段保持为空，不用示例值覆盖服务端分析结果。

## 界面能力

- 本地目录输入、扫描进度、可匹配文件检查与玩家选择。
- 模块选择、ACC/切段/最短片段参数与爆发/常规/耐力预算编辑。
- ECharts 雷达图、横向排行、纵向分组柱状图、类别热图、难度–ACC 散点图和虚拟滚动片段表。
- RC/LN、总值/大类/小类、时长、50/100/200ms 窗口与融合方式筛选；明确展示覆盖率、样本规模、排除原因和重叠子类不可加和提示。
