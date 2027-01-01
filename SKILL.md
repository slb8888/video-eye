---
name: video-eye
description: 让 AI 看懂并"看见"视频。一条命令把视频压成 AI 可读的材料包：关键帧宫格总览(contact sheet)、带时间码的画面/语音时间线、语音转写(SRT+文本)、画面文字 OCR。适用于：用户给视频/录屏/教程/短视频/课程/会议录像(本地文件或 URL)要求总结、解析、拆解、找重点、生成字幕、提取画面文字、回答问题；或要求实时看屏幕/视频流/直播、查看某个时刻画面、持续盯画面变化；或提到"看下这个视频""视频里讲了什么""这视频讲了啥""视频内容""分析视频""看懂视频""字幕提取""视频拆解""实时视觉""看屏幕""看直播""盯着这个流"。只要任务涉及视频内容理解或实时视觉，就用本技能，不要凭文件名猜内容。
---

# video-eye · 视频理解引擎

把视频变成**多模态材料包**，然后由你（AI）阅读材料包来回答用户。

`<SKILL_DIR>` 即本文件所在目录（如 `~/.codebuddy/skills/video-eye`）。

**速度**：17s 视频 ≈ 2s；11.5s 手机录屏（13 关键帧/10 组文字）≈ 5s；60s 1080p ≈ 1.6s；6 分钟 ≈ 10s；静音视频更快（免转写）；二次运行命中缓存 ≈ 0.1s。
**可靠**：任何可选环节（语音/OCR/网络模型）失败都只降级不中断，报告里带 `状态 + 警告`。

## 一条命令（标准流程）

```bash
python3 <SKILL_DIR>/scripts/video_eye.py "<视频路径或URL>" --print summary
```

输出目录默认 `./video_eye_out/<视频名>/`，包含：

| 文件 | 内容 | 你怎么用 |
|---|---|---|
| `report.md` | 融合报告：元数据 + 速览（场景数/关键词）+ 时间线(画面文字/语音/关键帧) + 全文转写 | **主入口**，直接读 |
| `contact_sheet.jpg` | 全片关键帧宫格，每格带 `[时间码]` 标签 | **必须看**：一次性"看见"全片 |
| `frames/frame_NNN_<秒>.jpg` | 关键帧原图（宽 ≤960） | 需要细节/文字确认时打开 |
| `timeline.json` | 机器可读全量数据（meta/probe/transcript/timeline/frames/keywords/warnings） | 需要精确时间戳/结构化处理时读 |
| `transcript.srt` | 语音字幕（有语音时才生成） | 交付字幕用 |

## 你（AI）的阅读顺序

1. 读 `report.md` 的**速览**和**时间线**（或 `--print md` 直接把全文打到 stdout）。
2. 用图片读取工具打开 `contact_sheet.jpg` —— 这是你"看见"全片的唯一必需步骤。
3. 报告里某个时间点需要看清/确认（小字、图表、人物、界面）→ 打开报告里对应的 `frames/frame_XXX_*.jpg`。
4. 时间线已把**画面文字**和**语音**按时间归并到每个关键帧区间，并做了去重（连续相同画面文字标"同上一帧"）；直接引用其中时间码作答。
5. 若用户只要字幕：给 `transcript.srt` 或 `report.md` 的"完整语音转写"。

> 不要重新抽帧、不要自己用 ffmpeg 猜。报告里的时间戳来自帧 pts，可靠。OCR 文本只作辅助，看图才是"看见"。

## 常用配方

```bash
# 1) 快速浏览（最多 12 关键帧，抽帧更稀）
python3 <SKILL_DIR>/scripts/video_eye.py v.mp4 --mode fast

# 2) 细节模式（最多 48 关键帧、更密采样）
python3 <SKILL_DIR>/scripts/video_eye.py v.mp4 --mode deep --print md

# 3) 极致快（tiny 转写 + tesseract OCR；画面干净的字幕/PPT 够用）
python3 <SKILL_DIR>/scripts/video_eye.py v.mp4 --model tiny --ocr-engine tesseract

# 4) 只要语音转写（不抽帧不 OCR，最快）
python3 <SKILL_DIR>/scripts/video_eye.py v.mp4 --no-ocr --mode fast

# 5) 只分析某一区间（秒）
python3 <SKILL_DIR>/scripts/video_eye.py v.mp4 --start 30 --end 120

# 6) 网络视频 URL（需 yt-dlp）
python3 <SKILL_DIR>/scripts/video_eye.py "https://xxx/video" --print summary

# 7) 批量（一个输出根目录，每视频一个子目录）
python3 <SKILL_DIR>/scripts/video_eye.py a.mp4 b.mp4 --out /tmp/out

# 8) 程序化取结果
python3 <SKILL_DIR>/scripts/video_eye.py v.mp4 --print json
```

## 实时视觉：瞬看 `look` / 持续观看 `watch`

对标实时视觉能力：不只离线分析整片，还能**按任意时刻即时看画面**、**持续盯视频流并按时间增量上报画面变化与文字**。

### `look` — 瞬看任意时刻（亚秒级）

```bash
python3 <SKILL_DIR>/scripts/video_eye.py look v.mp4 --at 5.4 --at 12.2
```

输出每个时刻的帧路径 + RapidOCR 画面文字（默认宽 960，可用 `--width 1280` 提清晰度、`--no-ocr` 跳过文字）。**你拿到路径后直接用图片读取工具打开帧图，这就是"看见"该时刻**。支持 `--print json` 程序化消费；输入也支持 URL。

### `watch` — 持续观看（文件 / RTMP / RTSP / HLS / UDP）

```bash
# 持续看直播流，画面变化即上报（NDJSON 事件流 + latest.jpg）
python3 <SKILL_DIR>/scripts/video_eye.py watch "rtmp://.../live" --interval 1 --out /tmp/w

# 看 30 秒并同时实时转写语音
python3 <SKILL_DIR>/scripts/video_eye.py watch "rtsp://..." --max-seconds 30 --asr

# 只看画面变化、不识别文字（最省）
python3 <SKILL_DIR>/scripts/video_eye.py watch v.mp4 --interval 2 --no-ocr --print md
```

事件写入 `events.ndjson`（每行一条 JSON），stdout 同步流式输出：

| 事件 | 字段 | 含义 |
|---|---|---|
| `frame` | `t`（流内相对秒）、`wall`（启动后墙钟秒）、`diff`、`changed`、`frame`、`latest`、`ocr` | 抽到一帧；`changed=true` 表示画面变化且已 OCR 并更新 `latest.jpg` |
| `asr` | `t`、`asr` | `--asr` 开启时的增量语音（2s 分块，尽力而为） |
| `end` | `frames`、`elapsed`、`source_type`、`events_file`、`ocr_engine` | 观看结束 |

**你怎么用**：实时场景下读 `events.ndjson` 尾部或 `latest.jpg`，需要看清细节时对该时刻调用 `look`。`--interval` 控制抽帧间隔，`--change-thr`（默认 0.03）控制画面变化灵敏度，`--ocr-every N` 可强制每 N 秒 OCR 一次（即使画面没变）。`--max-seconds` 按墙钟严格限时，按 Ctrl+C / SIGTERM 都会清理 ffmpeg 子进程。

## 参数速查

| 参数 | 默认 | 说明 |
|---|---|---|
| `--mode fast\|standard\|deep` | `standard` | 关键帧预算 12 / 24 / 48，采样密度递增 |
| `--max-frames N` | 随 mode | 强制关键帧上限 |
| `--model` | `base` | whisper 模型：`tiny` 最快，`small` 更准（约 +1.5s），`medium` 最准（需下载） |
| `--lang` | `auto` | 语音语言，如 `zh`、`en`。中文自动繁转简 |
| `--ocr-engine` | `auto` | `auto`=RapidOCR 优先；`rapid` 质量好（复杂 UI/截图/小字）；`tesseract` 轻量快 |
| `--ocr-lang` | `chi_sim+eng` | 仅 tesseract 引擎用 |
| `--start / --end` | 全片 | 分析区间（秒） |
| `--frame-width` | 960 | 关键帧宽度上限（文字小可调到 1280） |
| `--no-audio` / `--no-ocr` | 关 | 跳过语音 / 跳过画面文字 |
| `--out DIR` | `./video_eye_out/...` | 输出目录 |
| `--force` | 关 | 忽略缓存重算（输入/参数不变时默认直接复用上次结果） |
| `--print summary\|md\|json\|quiet` | `summary` | stdout 输出形式 |
| `--workers N` | 5 | 并发度（seek 兜底 / tesseract 并发；RapidOCR 固定 2 并发） |
| `--keep-audio` | 关 | 保留抽取的 audio.wav |

退出码：`0` 成功；`2` 输入不存在/损坏/非媒体；`3` 部分完成（`status=partial`，看 warnings）；`1` 内部错误。

## 工作原理（用于判断输出可信度）

1. **探针**：ffprobe 拿时长/分辨率/帧率/音轨（VFR 手机录屏的异常 `r_frame_rate` 会回落到 avg 帧率/帧数推算）。
2. **候选帧**：单进程 ffmpeg 以 `select` 按间隔抽全片候选帧（目标宽度=frame_width）+ `showinfo` 解析每帧精确 `pts_time`；失败时降级并发单帧 seek。抽帧阶段约 0.2–2s（几分钟的视频）。
3. **关键帧选择**：相邻候选帧按 64×36 RGB 均值差去重；**场景切点**要求「差异 ≥ 自适应阈值 且 是前后邻域的尖峰（≥1.5× 邻域中位数）」，滑屏/运镜这类连续等幅变化不会被误标为切换；静止画面按 `max(2s, 时长/max_frames)` 才保留一帧；超预算时保留场景切点 + 均匀抽稀；≤8s 的短视频加密到 ≈0.35s 一帧。
4. **语音**：ffmpeg 抽 16k 单声道 wav → 先算 RMS，静音（< -55dBFS）直接跳过不加载模型 → faster-whisper（`base`，CTranslate2 int8，`vad_filter=True`，`beam_size=1`，ndarray 输入不依赖 PyAV）。中文自动 OpenCC t2s。
5. **画面文字**：**RapidOCR（PP-OCR ONNX，2 线程）** 优先——中英混排、截图/桌面/PPT 小字都能识别；按检测框聚成行、置信度 <0.55 丢弃、框间保留空格。未安装时回退 tesseract。**画面几乎相同的相邻关键帧归为一组只 OCR 一次**（结果复用到组内），OCR 组数上限：fast 6 / standard 10 / deep 16。
6. **调度**：先收语音转写，再跑 OCR（RapidOCR 2 并发 × 每实例 2 线程：比单线程顺序快约 30%，且避免与 whisper 抢核）。
7. **归并**：语音段按时间中点落入 `[t_i, t_{i+1})` 区间（报告显示起止区间）；OCR 文本挂在该帧；相同画面文字只写一次。
8. **关键词**：短语按去空格归一化聚合；含 ≥2 个过半帧高频 token 的导航/状态栏类短语（如"首页 去赚钱"）归入 `persistent_ui`（常驻界面文字），与内容 `keywords` 分开列出。
9. **宫格**：列数自适应（2..8 列，淘汰最长边 >3000，选最接近 4:3 观感的布局），竖屏录屏不会再拼出超长图。
10. **语音稀疏提示**：有人声但转写占比 <15% 时报告会提示"可能有 BGM 盖过人声导致漏识别"。

## 依赖

必需：`ffmpeg`/`ffprobe`。
推荐：`rapidocr-onnxruntime`（首选 OCR）、`faster-whisper`（语音）、`tesseract-ocr` + `tesseract-ocr-chi-sim`（OCR 兜底）、`opencc-python-reimplemented`（繁转简）、`Pillow`、`numpy`、`yt-dlp`（URL）。
缺失时自动降级并在报告 warnings 里写明，不报错退出。

```bash
pip3 install rapidocr-onnxruntime faster-whisper opencc-python-reimplemented yt-dlp
sudo apt-get install -y tesseract-ocr tesseract-ocr-chi-sim fonts-noto-cjk
```
模型缓存：`~/.cache/video-eye-models`（可用 `VIDEO_EYE_MODELS` 改）；首次用某个 whisper 模型需下载（base≈140MB，small≈460MB），之后本地加载。RapidOCR 模型随 pip 包安装，无额外下载。

## 故障排查

| 现象 | 处理 |
|---|---|
| `ffprobe 失败 / moov atom not found` | 文件损坏或下载未完成；退出码 2，如实告知用户 |
| `转写失败: 模型加载失败` | 模型未下载好（网络）；重试或换 `--model base`；或 `--no-audio` 先出画面 |
| `OCR 不可用` | `pip3 install rapidocr-onnxruntime`，或装 tesseract + chi_sim 语言包 |
| 状态 `partial` | 看 report 的"警告"，只是缺了某些模态，其余结果可用 |
| 复杂截图/桌面/网页文字识别差 | 确认引擎是 rapid（`--ocr-engine rapid`），`--frame-width 1280` 提升清晰度 |
| 想再快 | `--model tiny`（中文略降）、`--ocr-engine tesseract`、`--mode fast`；相同输入二次跑直接命中缓存 |
| OCR 嫌慢 | `--ocr-engine tesseract`（轻量快，适合干净大字幕/PPT） |
| 视频很长（>30 分钟） | 用 `--start/--end` 分段，或 `--mode fast` |
| 视频只有 2–3 秒 | 已自动加密采样（≈0.35s 一帧） |
| 直播 UDP 流首帧慢 | 裸 UDP 无重传，接入后最坏要等推流端一个 GOP 的关键帧；建议推流端 `-g 25` 或改用 RTMP/RTSP/HLS |
| `watch` 语音支线漏段 | `--asr` 用 2s 分块做尽力转写，音乐/静音门限会跳过；要完整转写请用标准模式 |

## 已知限制

- 画面理解靠**关键帧**，不是逐帧；一闪而过的内容可能错过（`--mode deep` 提高密度）。
- OCR 只覆盖代表帧（相同画面合并为一组，再按档位上限均匀抽：6/10/16 组），不是每帧都 OCR；OCR 有错字率（如"千问"→"干问"），关键判断请看帧图。
- 语音转写的低质量段会标「（低置信，仅供参考）」（`avg_logprob < -0.8`，通常是音乐盖住人声/外放录音），不要把它当作确凿内容。
- 只取第一条音轨；多音轨/多语言视频请自行指定或用 `--lang`。
- 不做视频内容"理解"本身——理解由你（AI）读报告 + 看图后完成；没有人脸识别/物体检测模型。
- `watch` 是**事件驱动**的画面变化/OCR 上报，不是逐帧语义理解；实时问答仍需你打开 `latest.jpg` 或 `look` 产出的帧图。
- `watch` 的 `t` 对直播源是启动后的墙钟秒（不保证等于流 PTS），文件源是流内相对秒。
