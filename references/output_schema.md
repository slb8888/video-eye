# `timeline.json` 字段说明

顶层对象：

| 字段 | 类型 | 说明 |
|---|---|---|
| `meta` | object | 本次运行参数与统计：`input`（源路径）、`mode`、`model`、`lang`、`max_frames`、`start`/`end`（分析区间，秒）、`frame_width`、`elapsed`（秒）、`status`、`warnings[]`、`ocr_used`、`version`、`generated_at` |
| `probe` | object | ffprobe 结果：`duration`、`width`、`height`、`fps`、`vcodec`、`acodec`、`has_video`、`has_audio`、`audio_channels`、`audio_sample_rate`、`bitrate`、`size`、`container` |
| `transcript` | object | `language`（检测语言）、`language_prob`、`model`、`segments[]`、`error`（若有）、`silent`（音轨为静音而跳过转写=true）。segment: `{start, end, text, avg_logprob, low_conf, no_speech_prob}`，`low_conf=true` 表示 `avg_logprob < -0.8`（音乐盖人声/外放录音时不可靠）；时间为**相对分析区间起点**（即加 `meta.start` 后为视频绝对时间） |
| `timeline` | array | 每个关键帧一个条目，见下表 |
| `frames` | array | `{index, t, ts, file, is_scene_cut, diff}`，`t` 为绝对秒，`file` 为相对输出目录路径 |
| `contact_sheet` | string\|null | 宫格图绝对路径（无画面帧时为 null） |
| `keywords` | array[string] | 在多帧画面文字中重复出现（≥2 帧）的内容短语，如 PPT 标题/重复字幕 |
| `persistent_ui` | array[string] | 常驻界面文字（导航栏/状态栏/水印等，出现在近半及以上有文字帧），不是内容，用于识别 App/界面 |
| `warnings` | array[string] | 降级/异常说明；非空时 `status = "partial"` |
| `status` | string | `ok` \| `partial` |

`timeline[]` 条目：

| 字段 | 类型 | 说明 |
|---|---|---|
| `index` | int | 关键帧序号，从 0 起 |
| `t` | float | 该帧绝对时间（秒） |
| `ts` | string | `HH:MM:SS.s` |
| `frame` | string | 关键帧相对路径 `frames/frame_<序号>_<秒>.jpg` |
| `is_scene_cut` | bool | 该帧是否为场景切换点（相邻候选帧 RGB 差异超过自适应阈值） |
| `diff` | float | 与前一候选帧的 64×36 RGB 均值差（0–1），0 表示几乎未变 |
| `ocr` | string | 该帧画面文字（已过滤低置信度词、已去中文间空格），可能为空 |
| `asr` | array | 时间中点落在本帧区间 `[t, 下一帧 t)` 的语音段：`{start, end, text, low_conf}`，**绝对**秒 |

## 约定

- 所有 `t` / `start` / `end` 为**绝对时间**（除 `transcript.segments` 为相对分析区间起点，见上）。
- `start/end` 为 0 时表示分析全片。
- 无画面的输入（纯音频）时 `timeline` 为空、`frames` 为空、`transcript.segments` 有值。
- OCR 按「画面相似组」去重（相同画面只识别一次、组内共享结果），再按档位上限（6/10/16 组）均匀抽样，因此部分帧 `ocr` 为空是正常的；`ocr` 为 RapidOCR(优先) 或 tesseract(兜底) 的识别文本。
- `is_scene_cut` 同时要求帧差超过自适应阈值且是邻域尖峰：滑屏/运镜等连续变化不会误标为场景切换。
- `contact_sheet.jpg` 的列数自适应（2..8 列），布局接近 4:3 观感且最长边 ≤3000px。
- 运行缓存键包含 `ocr_engine`；升级 OCR 引擎或切 `--ocr-engine` 后旧缓存自动失效。
- 缓存：`manifest.json` 记录参数指纹；同参数二次运行直接复用输出。

## `watch` 事件流 `events.ndjson`

`watch` 子命令按行追加 JSON 事件（NDJSON），无外层对象：

| 事件 | 字段 | 说明 |
|---|---|---|
| `frame` | `seq`, `type`, `t`, `wall`, `diff`, `changed`, `frame?`, `latest?`, `ocr?` | `t` 为流内相对秒（文件源）或启动后墙钟秒（直播源）；`wall` 恒为启动后墙钟秒；`changed=true` 时必带 `frame`/`latest`/`ocr`（若启用 OCR） |
| `asr` | `seq`, `type`, `t`, `asr` | `--asr` 开启时的增量语音，尽力而为 |
| `end` | `seq`, `type`, `frames`, `elapsed`, `source_type`(`live`/`file`), `events_file`, `ocr_engine` | 结束汇总，信号中断时也会写出 |

`look` 子命令 `--print json` 输出 `{input, duration, elapsed, results[]}`，每个 result 含 `{index, t, ts, frame, ocr, ok}`。
