# video-eye · Make AI understand and actually SEE videos

English | [简体中文](./README.md)

One command turns a video into an **AI-readable multimodal material pack**: contact-sheet keyframe overview, timestamped visual/audio timeline, speech transcript (SRT + text), and on-screen text OCR. Works on local files, URLs, and live streams (RTMP/RTSP/HLS/UDP).

> Design goal: **the AI reads the report and contact sheet first, then zooms into frames** — understanding is done by the AI; the tool's job is to lay the video out for it.

## Features

- **Fast**: single-pass batch frame extraction (`select` + `showinfo` for exact timestamps); near-identical frames share one OCR pass; silent videos skip the speech model entirely. 17s video ≈ 2s, 60s 1080p ≈ 1.6s, 6 minutes ≈ 10s, cached re-runs ≈ 0.1s
- **Accurate**: RapidOCR (PP-OCR ONNX) handles mixed Chinese/English and small UI text, tesseract as fallback; faster-whisper transcription with automatic Traditional→Simplified Chinese conversion; scene cuts require "absolute threshold + neighborhood spike", so pans and swipes don't false-positive
- **Robust**: every optional stage (speech/OCR/model download) degrades gracefully instead of failing — status and warnings live in the report
- **Real-time**: `look` inspects any instant in under a second; `watch` follows a stream/file and emits incremental visual-change / on-screen-text / speech events (NDJSON)
- **Multilingual**: reports via `--report-lang zh|en`; OCR natively handles mixed CJK/Latin text; speech language auto-detected
- **AI-friendly**: outputs `report.md` + `contact_sheet.jpg` + `timeline.json`, designed for AI consumption — schema in [references/output_schema.md](./references/output_schema.md)

## Install

```bash
# Required
sudo apt-get install -y ffmpeg          # or brew install ffmpeg
pip3 install Pillow numpy

# Recommended (OCR + speech + zh conversion + URL downloads)
pip3 install rapidocr-onnxruntime faster-whisper opencc-python-reimplemented yt-dlp

# Optional (OCR fallback)
sudo apt-get install -y tesseract-ocr tesseract-ocr-chi-sim
```

Whisper models download on first use (base ≈ 140MB) into `~/.cache/video-eye-models` (override with `VIDEO_EYE_MODELS`).

## Quick start

```bash
# 1) Standard analysis: report + contact sheet + timeline + transcript
python3 scripts/video_eye.py video.mp4 --print summary

# 2) Look at any instant (sub-second; prints frame path + OCR text)
python3 scripts/video_eye.py look video.mp4 --at 5.4 --at 12.2

# 3) Follow a live stream (emits events on visual change, NDJSON)
python3 scripts/video_eye.py watch "rtmp://host/live" --interval 1 --max-seconds 30

# 4) Watch 30s while transcribing speech in real time
python3 scripts/video_eye.py watch "rtsp://host/stream" --max-seconds 30 --asr

# 5) English report
python3 scripts/video_eye.py video.mp4 --report-lang en

# 6) URL / batch / segment
python3 scripts/video_eye.py "https://example.com/v.mp4"
python3 scripts/video_eye.py a.mp4 b.mp4 --out /tmp/out
python3 scripts/video_eye.py video.mp4 --start 30 --end 120
```

## Output layout

```
video_eye_out/video/
├── report.md          # fused report: overview + timeline (on-screen text / speech / keyframes) + full transcript
├── contact_sheet.jpg  # keyframe contact sheet (adaptive columns, timecoded)
├── timeline.json      # machine-readable data (meta/probe/transcript/timeline/keywords)
├── transcript.srt     # speech subtitles (when speech exists)
└── frames/            # keyframe images
```

## Common options

| Option | Default | Notes |
|---|---|---|
| `--mode fast\|standard\|deep` | `standard` | keyframe budget 12 / 24 / 48 |
| `--model` | `base` | whisper model: `tiny` fastest, `small` more accurate |
| `--ocr-engine` | `auto` | `rapid` (default, better quality) / `tesseract` (lighter, faster) |
| `--report-lang` | `zh` | report language `zh` / `en` |
| `--start / --end` | whole video | segment to analyze (seconds) |
| `--no-audio / --no-ocr` | off | skip speech / skip on-screen text |
| `--force` | off | ignore cache and recompute |

See `python3 scripts/video_eye.py --help` for everything.

## How it works

1. **Probe**: ffprobe metadata (abnormal VFR screen-recording frame rates get corrected)
2. **Candidates**: single-process ffmpeg batch extraction + `showinfo` exact pts; falls back to concurrent per-frame seeks
3. **Keyframes**: dedup on 64×36 RGB diff; scene cut = adaptive threshold + neighborhood spike; over budget → keep cuts + uniform thinning
4. **Speech**: 16k wav → RMS silence gate (< -55dBFS skips model) → faster-whisper int8 → OpenCC t2s
5. **On-screen text**: RapidOCR first, row grouping + confidence filter; near-identical frames share one OCR pass
6. **Fusion**: speech segments mapped into frame intervals; keywords / persistent_ui / contact sheet generated

## Benchmarks

| Input | Time |
|---|---|
| 17s 720p multi-scene (speech + burned-in subs) | 2.2–2.3s |
| 11.5s phone screen recording (13 keyframes / 10 text groups) | ≈ 5s |
| 60s 1080p | 1.6s |
| 6 minutes 720p | ≈ 10s |
| Re-run (cache hit) | 0.08s |
| `look` single instant | 0.7s |

## Known limitations

- Understanding is keyframe-based; ultra-brief content can be missed (`--mode deep` helps)
- OCR has an error rate — verify important text on the frame image; low-confidence speech is flagged
- Raw UDP streams have no retransmission; join latency depends on the publisher's GOP — prefer RTMP/RTSP/HLS or `-g 25` on the publisher
- No built-in vision LLM — "understanding" happens when the calling AI reads the report and views the frames

## License

[MIT](./LICENSE)
