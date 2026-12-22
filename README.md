# MalodyV Metrics

本项目是本地运行的 4K 玩家分析面板。Python/FastAPI 后端只监听 `127.0.0.1`，使用 SQLite 保存阶段缓存与分析结果；React + ECharts 前端通过同源 `/api` 与后端通信。

## 环境

- Python 3.11 或更新版本
- Node.js 20 或更新版本
- MalodyV 回放和谱面可选；osu! 未安装时也可手动导入 `.osr` 与 `.osu`
- Fixed Density、谱面分类和 Baka 算法源码已包含在 `vendor/` 中。运行时默认使用仓库内版本，无需单独检出算法仓库。
- `MALODY_REWORK_ROOT` 和 `MALODY_BAKA_TOOLKIT_ROOT` 可选，用于显式指定替代源码目录。

## 启动

在项目根目录安装并运行后端：

```powershell
python -m pip install -r backend/requirements.txt
python -m backend.app
```

本机启动脚本将后端监听在 `127.0.0.1:8010`，前端 Vite 监听在 `127.0.0.1:5174`；生产构建从本机应用缓存目录提供。开发时，在另一个 PowerShell 窗口启动 Vite：

```powershell
Set-Location frontend
npm install
npm run dev
```

打开 Vite 显示的本地地址。扫描页接受回放目录与谱面根目录的绝对路径，并递归寻找 `.mrv`、可解析的 `.mr`、`.osr`、`.mc` 和 `.osu` 文件。若目录中同时有 osu! 与 Malody 数据，谱面按各自 MD5 配对。 osu! 输入仅支持 4K Mania，Malody 输入仅支持 4K Key。

## 当前分析口径

- Malody `.mrv` 忽略回放保存的 `HitNote` 判定结果/标志、判定等级、Pro/自定义判定和成绩计数，只按 4K indexed 按下/抬起事件与谱面轨道时序一对一重建 delta，再交给小写 Baka ACC 模块评分。头判 delta 为 `round(note.start.OffsetInt) - indexed_down.time`；LN 尾判 delta 为 `round(note.end.OffsetInt) - indexed_up.time`。输入事件在 ±200ms 自有匹配范围内按同轨顺序匹配，超出范围或无输入的 note 由 Baka 作为未命中计分；客户端版本不影响资格或分数。缺失或歧义的 LN 抬键只使相应 LN ACC 不可用，RC 仍可使用已对齐的头判。旧 `.mr` 可在 SHA-256 绑定的人工确认中声明玩家身份、Mod 和完整 4K 键码轨道映射；客户端判定规则无需确认。含 hold 的旧 `.mr` 因缺少逐 note 抬键事件仍不计 LN。
- Malody `.mc` 时间线遵循授权客户端 `ParserMC` 对首个 BPM `delay` 的实际初始化过程；该解析路径先建立带 delay 的首个时间点，又用它本身计算偏移，会将首个 delay 计两次。此规则有固定单测，并用 Steam 的真实谱面/回放配对交叉验证。
- osu!mania `.osr` 通过授权工具链匹配按键与谱面 note；`.osr` 保存的判定计数不参与资格、对齐或计分。
- 固定密度模块使用授权 Node worker；分类器读取 4K 原始时间区间。分类与难度输入均保留原始 note 时间，不压缩片段内部空白。可替换难度模块另收到含边缘静音的 `duration_ms` 并纳入缓存键；授权 Fixed Density 的现行特征由 note/hold 时序计算，最后一个 note 后的静音不改变其输出。
- 小写二次 `baka` 的单 note 分值为 `max(0, 1 - (|Δ| / M)²)`；LN 小类使用小写 `baka-e`，尾判窗口为 `1.5M`。Miss 窗口分别计算，默认 `M=50/100/200ms`。
- 每个维度先在完整原始 note 时间跨度上构造稀疏节选：仅保留起点落入合并标签区间的 note，删除区间外 note；保留入选 note 的原始绝对时间戳和原谱面跨度，不压缩标签之间的空白。随后才按无 note 空档严格大于可配置 `break_gap_seconds`（默认 2 秒）切分。保留原有全部评分门槛：长度不超过 5 秒或 ACC 低于 90% 的片段不参与截断与融合，爆发、常规和耐力分别采用 100/500/500 秒小类预算与 500/1000/1000 秒大类/总值预算，超过预算的最后一个片段不切开。
- ACC 门槛、切段空白、最短片段、爆发/常规时长边界、50/100/200ms ACC 窗口、各时长预算、片段融合权重及可选 Fixed Density OD 覆盖都可在模块/参数页配置；OD 默认沿用谱面值（Malody 默认按 8）。拼接重算遇到不同谱面 OD 时，默认按片段可评分 note 数加权，也可配置为按片段时长加权；配置快照会保留该选择。
- 结果页的“片段 ACC”滑块仅过滤片段级图表与样本计数，不会重算已完成分析的维度分值或覆盖率；需要更改评分门槛时，应在模块/参数页调整 ACC 门槛后重新运行分析。
- 结果是“按难度筛选的有效曝光表现指标”，不是统计置信区间。覆盖率低于 90% 时仍显示估值并提示数据不足。

## 数据与插件

- 本机启动器将 SQLite 数据、扫描历史、分析结果和阶段缓存保存在 `%LOCALAPPDATA%\MalodyVMetrics`。前端构建缓存、日志、测试数据库和临时文件也放在该用户数据目录中。重启本地服务时，启动器向后端发送正常关停信号并等待正在运行的任务完成后再重启。使用 `start-local.ps1 -StopOnly` 可安全停止本项目前后端。
- `MALODY_METRICS_NODE_TIMEOUT` 指定单次 Node 算法请求超时秒数（默认 `180`）。
- 阶段缓存以源文件 SHA-256、数据格式、算法/模块代码指纹和参数生成键；更换融合算法不会使解析与对齐缓存失效。每次扫描仍枚举目录并核验文件元数据；本地 NTFS 上使用文件 ID、LastWriteTime 与 ChangeTime 判断内容摘要是否仍可复用，元数据变化时重新计算 SHA-256。其他文件系统或无法可靠取得变更时间的平台采用保守的逐次哈希。命中缓存可省去解析和后续算法重跑。
- `backend/modules/<module-id>/manifest.json` 可登记额外 Python/JavaScript 模块。新代码默认不加载；应先审阅实现并将其显式加入信任配置。Manifest 本身不是安全沙箱。
- V1 自定义模块可替换 `replay_parser`、`chart_parser`、`alignment`、`classifier`、`segmenter`、`difficulty`、`rc_accuracy`、`ln_accuracy`、`selector` 和 `fusion`；内置解析器提供自动分派适配器。自定义模块需在 manifest 提供 `id`、`stage`、`language: "Python"` 或 `"JavaScript"`，以及模块目录内 `.py` 或 `.mjs` 的 `entrypoint`。信任动作会对 manifest、源码目录和入口文件生成 SHA-256 快照；任一文件变化后必须重新审阅和信任。入口导出 `run(payload)`；`classifier` 阶段返回相对首个 note 的 raw 区间列表，`alignment` 返回覆盖每个 note 与 hold tail 的完整观测；`time_ms` 使用判定时钟下的谱面时间（Malody 使用相应 `OffsetInt`，osu! 使用解析后的 note 时间），每项同时提供实际回放事件时间；命中 delta 必须精确满足 `delta_ms = time_ms - event_time_ms`，未命中时二者均为空，核心独立核对后才评分。`segmenter` 必须恰好分配分类区间内全部 note、连续覆盖区间时间并保留边缘/片段间空白，`selector` 只能选择候选集内完整片段 ID 且须按难度降序返回，`difficulty` 接收原始时间结构 `notes`、`origin_ms`、含边缘静音的 `duration_ms`、OD 与 rate，并返回 `{ "rcValue": number|null, "lnValue": number|null }`，`rc_accuracy`/`ln_accuracy` 返回 `[0,1]` 的有限 ACC。模块参数由 manifest 声明并校验；未知或不匹配的模块输出不进入评分。解析器模块变化会要求重新扫描；其身份进入解析与所有下游缓存依赖。
- 旧 `.mr` 默认不计分，用户可逐回放声明玩家身份、Mod 和 4K 键码轨道映射；不要求客户端版本、判定等级、Pro 或自定义判定声明，也不核对保存的判定汇总。文件 SHA‑256 与人工身份确认绑定，防止回放替换造成声明复用。含 hold 的旧 `.mr` 拒绝计分，因为该格式没有逐 note 尾部输入事件。
- 前端所有文件读取都由本机后端执行；后端不开放到局域网，且仅接受本地 Host 与受支持的开发/应用 Origin。

## 验证

```powershell
python -m unittest discover -s backend/tests -v
python -m compileall backend
Set-Location frontend
npm run build
npm run test:browser
```

The deterministic Steam-file acceptance tests run only when explicitly enabled; they read two named local `.mrv`/`.mc` pairs and copy the Adularia pair into a temporary directory for a full scan-and-analysis run:

```powershell
$env:MALODY_METRICS_REAL_TEST_ROOT = '<MalodyV installation directory>'
python -m unittest backend.tests.test_real_malody -v
```
