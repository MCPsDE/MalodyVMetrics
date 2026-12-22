# 自定义模块

每个扩展放入 `backend/modules/<module-id>/`，提供 `manifest.json` 和 Python `.py` 或 JavaScript `.mjs` 入口。模块是任意本机代码，manifest 不构成沙箱；默认不加载。先自行审阅全部源码，再在 Web UI 点击“信任并启用”。信任与文件指纹绑定，目录文件发生变化后必须重新审阅和信任。

V1 开放 `replay_parser`、`chart_parser`、`alignment`、`classifier`、`segmenter`、`difficulty`、`rc_accuracy`、`ln_accuracy`、`selector` 与 `fusion` 阶段。自动解析器按来源/后缀分派内置 parser；选择自定义 parser 时，它必须处理扫描目录中该阶段所有相关格式。

示例 manifest：

```json
{
  "id": "my-acc",
  "name": "我的 ACC 模型",
  "stage": "rc_accuracy",
  "version": "1.0.0",
  "input_type": "RcAlignmentObservations",
  "output_type": "AccuracyFraction",
  "language": "Python",
  "entrypoint": "plugin.py",
  "description": "自定义 RC ACC 评分。",
  "parameters": {
    "miss_window_ms": {
      "type": "choice",
      "values": [50, 100, 200],
      "default": 100
    },
    "scale": {
      "type": "number",
      "min": 0,
      "max": 2,
      "default": 1
    }
  }
}
```

`version`、`input_type` 与 `output_type` 是必填字段；I/O 类型必须与阶段合同完全一致：

| 阶段 | 输入类型 | 输出类型 |
| --- | --- | --- |
| `replay_parser` | `ReplayFilePayload` | `CanonicalReplay` |
| `chart_parser` | `ChartFilePayload` | `CanonicalChart` |
| `alignment` | `ChartReplayPair` | `PerNoteAlignment` |
| `classifier` | `CanonicalChart` | `RawPatternIntervals` |
| `segmenter` | `PatternNoteInterval` | `OrderedFragments` |
| `difficulty` | `FragmentNotes` | `RcLnDifficulty` |
| `rc_accuracy` | `RcAlignmentObservations` | `AccuracyFraction` |
| `ln_accuracy` | `LnAlignmentObservations` | `AccuracyFraction` |
| `selector` | `CandidateFragments` | `SelectedFragmentIds` |
| `fusion` | `SelectedFragments` | `CompositeScore` |

JavaScript 入口使用 `"language": "JavaScript"` 与 `"entrypoint": "plugin.mjs"`。它由常驻 Node worker 执行，worker 限制入口真实路径必须位于受信任的 `backend/modules` 子目录内。

入口模块必须实现 `run(payload)`：

- `classifier`：`payload` 有 `chart`、`osu_text`、`source`；返回列表，每项包含 `family`、`subtype`（可为 `null`）、相对首个 note 的 `start_ms`/`end_ms`。
- `chart_parser`：`payload` 有 `path`、`format`、`source`、`file_sha256`、`content_base64`、`parameters`；返回规范化 4K 谱面对象，包括与原文件 MD5 一致的 `chart_hash`、唯一 note ID、轨道/时间、`timing_points`、`overall_difficulty`、`osu_text` 和 `classifier_origin_ms`。
- `replay_parser`：同样接收文件格式、来源、内容与指纹；返回规范化回放对象，包括 `format`、`source`、谱面 MD5、玩家身份、模式、Mod 与输入事件。保存的判定结果/等级/Pro 设置和成绩计数仅作原始元数据，不得决定资格、事件对齐或 ACC；格式解析不能从文件不存在的信息中推断玩家身份。
- `alignment`：`payload` 有规范化 `chart`、`replay` 和 `source`；返回完整逐 note `observations` 和每个 hold 的 `hold_tails`。头判及尾判 ID 必须分别完整、唯一；每项包含判定时钟下的谱面 `time_ms` 与实际回放事件 `event_time_ms`。Malody 的 `time_ms` 使用相应 `OffsetInt`，osu! 使用解析后的 note 时间。成功命中须提供有限有符号 `delta_ms = time_ms - event_time_ms`，且等式精确成立；未命中须将 `delta_ms` 和 `event_time_ms` 都置空；核心会独立核验该关系后才计算 ACC。
- `segmenter`：`payload` 有规范化 `notes`、`interval`、`break_gap_seconds`、`dimension_id`、`scope`；返回片段列表，每项为 `{ "note_ids": string[], "start_ms": number, "end_ms": number }`。每个区间 note 必须恰好出现一次并保持先后顺序；超过 `break_gap_seconds` 的无 note 空档必须分段；片段时间范围必须连续覆盖完整分类区间（末端可延伸至 hold 尾），不得重叠或丢失片段间静音；头尾边缘空白必须保留。
- `selector`：`payload` 有通过 ACC 门槛的 `fragments`、`target_seconds`、`duration_class`、`min_accuracy`、`miss_window_ms`、`scope`；返回按难度从高到低排列的 `fragment.id` 列表。核心会验证难度顺序、ID 都来自候选、无重复、预算只允许最后一个完整片段超额，不接受自造或拆分片段。
- `difficulty`：自定义难度模块的 `payload` 有原始时间结构的 `notes`、`origin_ms`、`duration_ms`（从 origin 到片段终点，包含保留的边缘静音）、`overall_difficulty`、`rate`；返回 `{"rcValue": number|null, "lnValue": number|null}`。自定义模块的 `duration_ms` 变化会使其难度缓存失效。内置 Fixed Density 由 note/hold 时序计算，不使用最后一个 note/hold 之后的额外尾部静音。
- `rc_accuracy` / `ln_accuracy`：`payload` 有 `observations`、`miss_window_ms`、`scope`、`include_ln_tails`；返回 `[0, 1]` 内 ACC 比例。缺失观测不可默认为成功命中。
- `fusion`：`payload` 有按难度排序并截断的片段、`weight_by`、`miss_window_ms`、`scope`；返回有限复合分值。

各阶段由核心验证结构与数值范围。入口目录和全部源文件必须真实位于模块自身目录内；符号链接不受信任。
