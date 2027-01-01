# video-eye · 让 AI 看懂并"看见"视频

[English](./README_EN.md) | 简体中文

一条命令把视频变成 **AI 可读的多模态材料包**：关键帧宫格总览、带时间码的画面/语音时间线、语音转写（SRT + 文本）、画面文字 OCR。支持本地文件、URL 和实时视频流（RTMP/RTSP/HLS/UDP）。

> 设计目标：**AI 先看报告和宫格图，再看细节帧**——理解由 AI 完成，工具负责把视频"摊开"给 AI 看。

## 特性

- **快**：单进程批量抽帧（`select` + `showinfo` 精确时间戳）；相似画面只 OCR 一次；静音视频跳过语音模型。17s 视频 ≈ 2s，60s 1080p ≈ 1.6s，6 分钟 ≈ 10s，二次运行命中缓存 ≈ 0.1s
- **准**：RapidOCR（PP-OCR ONNX）识别中英混排/UI 小字，tesseract 兜底；faster-whisper 语音转写，中文自动繁转简；场景切点要求"绝对阈值 + 邻域尖峰"，滑屏/运镜不误报
- **稳**：任何可选环节（语音/OCR/网络模型）失败只降级不中断，报告里带状态与警告
- **实时**：`look` 亚秒级瞬看任意时刻；`watch` 持续观看流/文件，按时间增量输出画面变化、文字、语音事件（NDJSON）
- **多语言**：报告输出支持 `--report-lang zh|en`；OCR 原生中英混排；语音自动检测语言
- **AI 友好**：输出 `report.md` + `contact_sheet.jpg` + `timeline.json`，专为 AI 阅读设计，字段见 [references/output_schema.md](./references/output_schema.md)

## 安装

```bash
# 必需
sudo apt-get install -y ffmpeg          # 或 brew install ffmpeg
pip3 install Pillow numpy

# 推荐（OCR + 语音 + 繁转简 + URL 下载）
pip3 install rapidocr-onnxruntime faster-whisper opencc-python-reimplemented yt-dlp

# 可选（OCR 兜底）
sudo apt-get install -y tesseract-ocr tesseract-ocr-chi-sim
```

whisper 模型首次使用自动下载（base ≈ 140MB），缓存于 `~/.cache/video-eye-models`（可用 `VIDEO_EYE_MODELS` 改路径）。

## 快速开始

```bash
# 1) 标准分析：报告 + 宫格 + 时间线 + 转写
python3 scripts/video_eye.py video.mp4 --print summary

# 2) 瞬看任意时刻（亚秒级，输出帧路径 + OCR 文字）
python3 scripts/video_eye.py look video.mp4 --at 5.4 --at 12.2

# 3) 持续观看直播流（画面变化即上报，NDJSON 事件流）
python3 scripts/video_eye.py watch "rtmp://host/live" --interval 1 --max-seconds 30

# 4) 看 30 秒并同时实时转写语音
python3 scripts/video_eye.py watch "rtsp://host/stream" --max-seconds 30 --asr

# 5) 英文报告
python3 scripts/video_eye.py video.mp4 --report-lang en

# 6) 网络视频 URL / 批量 / 片段
python3 scripts/video_eye.py "https://example.com/v.mp4"
python3 scripts/video_eye.py a.mp4 b.mp4 --out /tmp/out
python3 scripts/video_eye.py video.mp4 --start 30 --end 120
```

## 输出结构

```
video_eye_out/video/
├── report.md          # 融合报告：速览 + 时间线（画面文字/语音/关键帧）+ 全文转写
├── contact_sheet.jpg  # 关键帧宫格总览（列数自适应，带时间码）
├── timeline.json      # 机器可读全量数据（meta/probe/transcript/timeline/keywords）
├── transcript.srt     # 语音字幕（有语音时）
└── frames/            # 关键帧原图
```

## 常用参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--mode fast\|standard\|deep` | `standard` | 关键帧预算 12 / 24 / 48 |
| `--model` | `base` | whisper 模型：`tiny` 最快，`small` 更准 |
| `--ocr-engine` | `auto` | `rapid`（默认，质量好）/ `tesseract`（轻量快） |
| `--report-lang` | `zh` | 报告输出语言 `zh` / `en` |
| `--start / --end` | 全片 | 分析区间（秒） |
| `--no-audio / --no-ocr` | 关 | 跳过语音 / 跳过画面文字 |
| `--force` | 关 | 忽略缓存重算 |

完整参数见 `python3 scripts/video_eye.py --help`。

## 工作原理

1. **探针**：ffprobe 元数据（VFR 录屏的异常帧率自动修正）
2. **候选帧**：单进程 ffmpeg 批量抽帧 + `showinfo` 解析精确 pts；失败降级并发 seek
3. **关键帧**：64×36 RGB 差值去重；场景切点 = 自适应阈值 + 邻域尖峰；超预算时保留切点 + 均匀抽稀
4. **语音**：16k wav → RMS 静音门限（< -55dBFS 跳过）→ faster-whisper int8 → OpenCC 繁转简
5. **画面文字**：RapidOCR 优先，按检测框聚行 + 置信度过滤；相似画面分组只识别一次
6. **融合**：语音按时间归并到帧区间，生成 keywords / persistent_ui / 宫格

## 实测基准

| 输入 | 耗时 |
|---|---|
| 17s 720p 多场景（语音+字幕） | 2.2–2.3s |
| 11.5s 手机录屏（13 关键帧/10 组文字） | ≈ 5s |
| 60s 1080p | 1.6s |
| 6 分钟 720p | ≈ 10s |
| 二次调用（缓存命中） | 0.08s |
| `look` 单时刻 | 0.7s |

## 已知限制

- 画面理解靠关键帧，一闪而过的内容可能错过（`--mode deep` 提高密度）
- OCR 有错字率，关键判断以帧图为准；低置信语音段会标注「仅供参考」
- 裸 UDP 流无重传，接入延迟取决于推流端 GOP；建议 RTMP/RTSP/HLS 或推流端 `-g 25`
- 不内置视觉大模型——"理解"由调用方 AI 读报告 + 看图完成

## License

[MIT](./LICENSE)
