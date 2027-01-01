#!/usr/bin/env python3
"""
video-eye: 把视频压缩成 AI 可读的多模态材料包。

产物 (输出目录):
  report.md         融合报告：元数据 + 时间线(语音/画面文字/关键帧) + 全文转写
  timeline.json     机器可读全量结构化数据
  frames/*.jpg      关键帧（带时间码文件名）
  contact_sheet.jpg 全片关键帧宫格总览（一张图看全片）
  audio.wav         音轨（--keep-audio 时保留）
  transcript.srt    语音字幕

依赖: ffmpeg/ffprobe 必需；faster-whisper 可选(语音)；tesseract 可选(OCR)；yt-dlp 可选(URL)。
设计原则: 任何可选环节失败只降级不中断，输出 status=ok|partial。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import io
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

VERSION = "1.5.0"
MODELS_DIR = os.environ.get("VIDEO_EYE_MODELS", os.path.expanduser("~/.cache/video-eye-models"))
HF_MIRROR = os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

MODE_DEFAULTS = {
    # mode: (max_frames, candidate_target, min_step)
    "fast": {"max_frames": 12, "cand_target": 24, "min_step": 1.0},
    "standard": {"max_frames": 24, "cand_target": 48, "min_step": 0.75},
    "deep": {"max_frames": 48, "cand_target": 96, "min_step": 0.4},
}

SCENE_THR = 0.09      # 相邻候选帧灰度均值差 >= 该值视为场景切点
DUP_THR = 0.012       # 低于该值视为重复画面
OCR_MAX_BY_MODE = {"fast": 6, "standard": 10, "deep": 16}


# ---------------------------------------------------------------- 基础工具
def run(cmd: list[str], timeout: int = 120, env: dict | None = None) -> tuple[int, str, str]:
    """执行外部命令，永不抛异常。返回 (rc, stdout, stderr)。"""
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except FileNotFoundError:
        return 127, "", f"executable not found: {cmd[0]}"
    except Exception as e:  # noqa: BLE001
        return 1, "", f"{type(e).__name__}: {e}"


def fmt_ts(sec: float, frac: bool = False) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    if frac:
        return f"{h:02d}:{m:02d}:{s:04.1f}"
    return f"{h:02d}:{m:02d}:{int(s):02d}"


def parse_rate(s: str) -> float:
    try:
        if "/" in s:
            a, b = s.split("/", 1)
            return float(a) / float(b) if float(b) else 0.0
        return float(s)
    except Exception:  # noqa: BLE001
        return 0.0


def have(exe: str) -> bool:
    return shutil.which(exe) is not None


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024.0
    return f"{n:.1f}TB"


# ---------------------------------------------------------------- 探针
class ProbeError(RuntimeError):
    pass


def ffprobe(path: Path) -> dict:
    cmd = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    rc, out, err = run(cmd, timeout=60)
    if rc != 0:
        raise ProbeError(f"ffprobe 失败 rc={rc}: {err.strip()[:300]}")
    try:
        data = json.loads(out)
    except Exception as e:  # noqa: BLE001
        raise ProbeError(f"ffprobe 输出无法解析: {e}") from e

    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"
              and s.get("disposition", {}).get("attached_pic", 0) == 0), None)
    if v is None:
        v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = None
    for src in ((fmt.get("duration"),), (v or {}).get("duration"), (a or {}).get("duration")):
        try:
            if src[0] not in (None, "", "N/A"):
                duration = float(src[0])
                break
        except (TypeError, ValueError):
            continue
    if duration is None:
        # 兜底：从 ffmpeg -i 的 stderr 解析 Duration
        rc2, _, err2 = run(["ffmpeg", "-hide_banner", "-i", str(path)], timeout=30)
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err2)
        if m:
            duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    if duration is None or duration <= 0:
        raise ProbeError("无法获取视频时长（文件可能损坏或不是视频）")

    fps = round(parse_rate(v.get("r_frame_rate", "0/1")), 3) if v else 0.0
    if v and (fps <= 0 or fps > 240):
        # VFR/手机录屏的 r_frame_rate 可能是时基(如 90000/1)，改用 avg 或 帧数/时长 推算
        alt = parse_rate(v.get("avg_frame_rate", "0/1"))
        if alt <= 0 or alt > 240:
            try:
                alt = float(v.get("nb_frames")) / duration
            except (TypeError, ValueError):
                alt = 0.0
        fps = round(alt, 3) if 0 < alt <= 240 else 0.0

    info = {
        "path": str(path),
        "size": int(fmt.get("size") or (path.stat().st_size if path.exists() else 0)),
        "duration": round(duration, 3),
        "container": fmt.get("format_name", ""),
        "bitrate": int(fmt["bit_rate"]) if str(fmt.get("bit_rate", "")).isdigit() else None,
        "width": int(v.get("width") or 0) if v else 0,
        "height": int(v.get("height") or 0) if v else 0,
        "fps": fps,
        "vcodec": (v or {}).get("codec_name", ""),
        "has_video": v is not None,
        "has_audio": a is not None,
        "acodec": (a or {}).get("codec_name", ""),
        "audio_channels": int((a or {}).get("channels") or 0),
        "audio_sample_rate": int((a or {}).get("sample_rate") or 0),
    }
    return info


# ---------------------------------------------------------------- URL 下载
def download_url(url: str, dest_dir: Path, timeout: int = 900) -> Path:
    if not have("yt-dlp"):
        raise RuntimeError("需要 yt-dlp 才能处理 URL 输入：pip install yt-dlp")
    dest_dir.mkdir(parents=True, exist_ok=True)
    out_tmpl = str(dest_dir / "%(title).80B [%(id)s].%(ext)s")
    cmd = [
        "yt-dlp", "--no-playlist", "-q", "--no-warnings",
        "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
        "--merge-output-format", "mp4",
        "-o", out_tmpl, url,
    ]
    rc, out, err = run(cmd, timeout=timeout)
    if rc != 0:
        raise RuntimeError(f"yt-dlp 下载失败 rc={rc}: {err.strip()[-400:]}")
    # 找最新生成的文件
    files = sorted(dest_dir.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
    files = [f for f in files if f.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov", ".flv", ".ts", ".m4v")]
    if not files:
        raise RuntimeError("yt-dlp 未产出可识别视频文件")
    return files[0]


# ---------------------------------------------------------------- 帧抽取
def frame_name(idx: int, t: float) -> str:
    return f"frame_{idx:03d}_{t:09.3f}.jpg"


def grab_frame(src: Path, t: float, out: Path, width: int, quality: int = 3, timeout: int = 45) -> bool:
    """精确抽取 t 秒处一帧，宽度不超过 width，保持比例。"""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-ss", f"{max(0.0, t):.3f}", "-i", str(src),
        "-frames:v", "1", "-an",
        "-vf", f"scale='min({width},iw)':-2:flags=bicubic",
        "-q:v", str(quality), "-f", "image2", "-y", str(out),
    ]
    rc, _, _ = run(cmd, timeout=timeout)
    return rc == 0 and out.exists() and out.stat().st_size > 0


def small_rgb(img_path: Path):
    """读小图 -> 64x36 RGB numpy；失败返回 None。"""
    try:
        import numpy as np
        from PIL import Image
        with Image.open(img_path) as im:
            im = im.convert("RGB").resize((64, 36), Image.BILINEAR)
            return np.asarray(im, dtype="float32") / 255.0
    except Exception:  # noqa: BLE001
        return None


def diff_of(a, b) -> float:
    try:
        import numpy as np
        return float(np.mean(np.abs(a - b)))
    except Exception:  # noqa: BLE001
        return 0.0


def schedule_params(start: float, end: float, mode: str, max_frames: int) -> float:
    """返回候选抽帧间隔(秒)。候选数受档位与 max_frames 约束。"""
    dur = max(0.05, end - start)
    cfg = MODE_DEFAULTS[mode]
    n_cand = min(cfg["cand_target"], max(max_frames * 2, 16), max(4, int(dur / cfg["min_step"]) + 1))
    if dur <= 8:  # 短视频加密采样，避免漏掉快速滑动/切换
        n_cand = max(n_cand, min(16, int(dur / 0.35) + 1))
    n_cand = max(4, n_cand)
    return max(dur / n_cand, 0.12)


def extract_candidates_batch(src: Path, start: float, dur: float, interval: float,
                             out_dir: Path, width: int, timeout: int = 600):
    """单进程批量抽帧：按间隔 select 输出候选帧(目标宽度)，并从 showinfo 解析精确时间戳。
    一次解码全片，比逐帧 seek 快一个数量级。返回 [{"t": 绝对秒, "path": Path}]，失败返回 None。"""
    vf = (
        f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{interval:.4f})',"
        f"scale='min({width},iw)':-2:flags=bicubic,showinfo"
    )
    base = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-nostats", "-y"]
    err, rc = "", 1
    for vfr_args in (["-fps_mode", "vfr"], ["-vsync", "vfr"]):
        cmd = (base + ["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(src), "-an", "-vf", vf]
               + vfr_args + ["-q:v", "2", "-f", "image2", str(out_dir / "c_%05d.jpg")])
        rc, _, err = run(cmd, timeout=max(60, min(timeout, int(dur * 2 + 180))))
        if rc == 0 or "fps_mode" not in err:
            break
    if rc != 0:
        return None
    pts = [float(x) for x in re.findall(r"pts_time:\s*([0-9]+(?:\.[0-9]+)?)", err)]
    files = sorted(out_dir.glob("c_*.jpg"))
    n = min(len(pts), len(files))
    if n == 0:
        return None
    return [{"t": round(start + pts[i], 3), "path": files[i]} for i in range(n)]


def extract_candidates_seek(src: Path, start: float, end: float, step: float,
                            tmp_dir: Path, timeout: int, workers: int):
    """兜底方案：并发单帧 seek 抽取候选帧。"""
    dur = max(0.05, end - start)
    n = max(2, min(200, int(round(dur / max(step, 0.05))) + 1))
    ts_list = [start + (dur - 0.001) * i / (n - 1) for i in range(n)]

    def _one(it):
        i, t = it
        p = tmp_dir / f"s{i:05d}.jpg"
        ok = grab_frame(src, t, p, width=320, quality=6, timeout=min(60, timeout))
        return {"t": round(t, 3), "path": p} if ok else None

    with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        got = list(ex.map(_one, list(enumerate(ts_list))))
    return [g for g in got if g]


def select_frames(cands: list[dict], max_frames: int, step: float, dur: float = 0.0) -> list[dict]:
    """基于相邻帧 RGB 差异去重 + 自适应场景切点识别，输出关键帧列表。"""
    vals = [c for c in cands if c.get("img") is not None] or list(cands)
    # 相邻候选帧差异序列（首帧无前帧，记 0，避免污染邻域统计）
    diffs: list[float] = []
    prev = None
    for c in vals:
        if prev is None or prev.get("img") is None or c.get("img") is None:
            diffs.append(0.0)
        else:
            diffs.append(diff_of(c["img"], prev["img"]))
        prev = c
    pos = sorted(d for d in diffs[1:] if d > 0.004)
    p90 = pos[min(len(pos) - 1, int(0.9 * (len(pos) - 1)))] if pos else 0.0
    scene_thr = max(0.028, min(0.10, 0.5 * p90))

    # 场景切点须同时满足：绝对阈值 + 相对前后邻域是"尖峰"（连续等幅变化如滑屏/运镜不算切点）
    scene_flags: list[bool] = []
    for i, d in enumerate(diffs):
        if i == 0:
            scene_flags.append(False)
            continue
        nb = [diffs[j] for j in range(max(0, i - 2), min(len(diffs), i + 3)) if j != i]
        nb_med = sorted(nb)[len(nb) // 2] if nb else 0.0
        scene_flags.append(d >= scene_thr and d >= max(1.5 * nb_med, 0.02))

    kept: list[dict] = []
    max_gap = max(2.0, dur / max(1, max_frames)) if dur else max(step * 3.0, 2.0)
    min_gap = max(step * 0.45, 0.35)

    for i, (c, d) in enumerate(zip(vals, diffs)):
        first = len(kept) == 0
        is_scene = (not first) and scene_flags[i]
        cand = {"t": c["t"], "diff": round(d, 4), "is_scene": is_scene, "cand": c}
        if first:
            kept.append(cand)
            continue
        gap = c["t"] - kept[-1]["t"]
        if is_scene:
            kept.append(cand)
        elif d < DUP_THR and gap < max_gap:
            continue  # 静止画面跳过
        elif gap >= min_gap:
            kept.append(cand)

    if not kept:
        kept = [{"t": vals[0]["t"], "diff": 0.0, "is_scene": False, "cand": vals[0]}]
    if kept[-1]["t"] < vals[-1]["t"] - 0.15:
        last = vals[-1]
        kept.append({"t": last["t"], "diff": 0.0, "is_scene": False, "cand": last})

    if len(kept) <= max_frames:
        return kept

    # 超预算: 保留场景切点，其余按时间均匀抽稀
    scenes = [k for k in kept if k["is_scene"]]
    others = [k for k in kept if not k["is_scene"]]
    if len(scenes) >= max_frames:
        idx = [round(i * (len(scenes) - 1) / (max_frames - 1)) for i in range(max_frames)]
        picked = [scenes[j] for j in sorted(set(idx))]
    else:
        quota = max_frames - len(scenes)
        if quota > 0 and others:
            idx = [round(i * (len(others) - 1) / max(quota - 1, 1)) for i in range(min(quota, len(others)))]
            picked = scenes + [others[j] for j in sorted(set(idx))]
        else:
            picked = scenes
    picked.sort(key=lambda k: k["t"])
    return picked


# ---------------------------------------------------------------- 音频与转写
def extract_audio(src: Path, out_wav: Path, start: float, dur: float, timeout: int = 600) -> bool:
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, start):.3f}", "-t", f"{dur:.3f}", "-i", str(src),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-y", str(out_wav),
    ]
    rc, _, _ = run(cmd, timeout=timeout)
    return rc == 0 and out_wav.exists() and out_wav.stat().st_size > 44


def model_dir_for(name: str) -> Path:
    return Path(MODELS_DIR) / f"faster-whisper-{name}"


def model_ready(name: str) -> bool:
    """检测本地缓存是否已有可用模型（兼容两种目录命名）。"""
    roots = [Path(MODELS_DIR) / f"models--Systran--faster-whisper-{name}",
             Path(MODELS_DIR) / f"faster-whisper-{name}",
             Path(MODELS_DIR) / f"models--mobiuslabsgmbh--faster-whisper-{name}"]
    for d in roots:
        if not d.exists():
            continue
        for f in d.rglob("model.bin"):
            if f.stat().st_size > 1024:
                return True
    return False


def load_wav_f32(path: Path):
    """读 16k 单声道 wav -> float32 ndarray（绕开 PyAV/av 版本兼容问题）。"""
    import wave
    import numpy as np
    with wave.open(str(path), "rb") as w:
        ch, sw, sr = w.getnchannels(), w.getsampwidth(), w.getframerate()
        raw = w.readframes(w.getnframes())
    if sw != 2:
        raise ValueError(f"unsupported sample width: {sw}")
    a = np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    return np.ascontiguousarray(a), sr


def transcribe(wav: Path, model_name: str, lang: str, timeout: int = 1800,
               prompt: str | None = None, log=print) -> dict:
    """faster-whisper CPU int8 转写。返回 {segments, language, language_prob, model, warning}。"""
    try:
        from faster_whisper import WhisperModel
    except Exception as e:  # noqa: BLE001
        return {"segments": [], "error": f"faster-whisper 不可用: {e}"}

    t0 = time.time()
    try:
        audio_data, sr = load_wav_f32(wav)
        if sr != 16000:
            return {"segments": [], "error": f"音频采样率异常: {sr}"}
    except Exception as e:  # noqa: BLE001
        return {"segments": [], "error": f"音频读取失败: {e}"}

    # 静音/空音轨快速跳过：不加载 whisper 模型
    try:
        import numpy as np
        rms = float(np.sqrt(np.mean(audio_data.astype("float64") ** 2))) if audio_data.size else 0.0
        if 20 * math.log10(max(rms, 1e-9)) < -55.0:
            return {"segments": [], "language": None, "language_prob": 0.0, "model": model_name,
                    "elapsed": round(time.time() - t0, 2), "warning": None, "silent": True}
    except Exception:  # noqa: BLE001
        pass

    os.environ.setdefault("HF_ENDPOINT", HF_MIRROR)
    kwargs = dict(device="cpu", compute_type="int8", download_root=MODELS_DIR,
                  cpu_threads=min(4, os.cpu_count() or 4))
    warn = None
    try:
        # 优先本地缓存；模型未就绪才联网下载
        model = WhisperModel(model_name, local_files_only=model_ready(model_name), **kwargs)
    except Exception as e:  # noqa: BLE001
        return {"segments": [], "error": f"模型加载失败({model_name}): {str(e)[:200]}"}

    def _run(vad: bool):
        kw = dict(
            language=None if lang in ("auto", "", None) else lang,
            beam_size=1, best_of=1, temperature=0.0,
            condition_on_previous_text=False,
            no_speech_threshold=0.6,
            vad_filter=vad,
        )
        if vad:
            kw["vad_parameters"] = dict(min_silence_duration_ms=500)
        if prompt:
            kw["initial_prompt"] = prompt
        segs, info = model.transcribe(audio_data, **kw)
        return list(segs), info

    try:
        try:
            segs_raw, info = _run(True)
        except Exception as e:  # noqa: BLE001  VAD 模型可能不可用 → 关闭 VAD 重试
            warn = f"VAD 失败已降级: {str(e)[:120]}"
            segs_raw, info = _run(False)

        segs = []
        for s in segs_raw:
            txt = (s.text or "").strip()
            if not txt:
                continue
            lp = float(getattr(s, "avg_logprob", 0.0) or 0.0)
            segs.append({
                "start": round(float(s.start), 2),
                "end": round(float(s.end), 2),
                "text": txt,
                "avg_logprob": round(lp, 3),
                "low_conf": bool(lp < -0.8),
                "no_speech_prob": round(float(getattr(s, "no_speech_prob", 0.0) or 0.0), 3),
            })
        det_lang = getattr(info, "language", None)
        if det_lang == "zh" or lang == "zh":
            try:
                from opencc import OpenCC
                cc = OpenCC("t2s")
                for s in segs:
                    s["text"] = cc.convert(s["text"])
            except Exception:  # noqa: BLE001
                pass
        return {
            "segments": segs,
            "language": det_lang,
            "language_prob": round(float(getattr(info, "language_probability", 0.0) or 0.0), 3),
            "model": model_name,
            "elapsed": round(time.time() - t0, 2),
            "warning": warn,
        }
    except Exception as e:  # noqa: BLE001
        return {"segments": [], "error": f"转写失败: {type(e).__name__}: {str(e)[:200]}"}


def make_srt(segments: list[dict], offset: float = 0.0) -> str:
    def ts(x: float) -> str:
        x = max(0.0, x)
        h = int(x // 3600); m = int((x % 3600) // 60); s = int(x % 60); ms = int(round((x - int(x)) * 1000))
        if ms == 1000:
            ms = 0; s += 1
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    out = []
    for i, s in enumerate(segments, 1):
        out.append(f"{i}\n{ts(s['start'] + offset)} --> {ts(s['end'] + offset)}\n{s['text']}\n")
    return "\n".join(out)


# ---------------------------------------------------------------- OCR
def group_similar_frames(frames: list[dict], thr: float = 0.012) -> list[list[int]]:
    """把画面几乎相同的相邻关键帧归为一组（组内只需 OCR 一次）。"""
    groups: list[list[int]] = []
    prev = None
    for i, f in enumerate(frames):
        img = small_rgb(Path(f["file"]))
        if prev is not None and img is not None and diff_of(img, prev) < thr:
            groups[-1].append(i)
        else:
            groups.append([i])
            prev = img
    return groups


def ocr_langs(requested: str) -> str | None:
    if not have("tesseract"):
        return None
    rc, out, err = run(["tesseract", "--list-langs"], timeout=20)
    avail = set()
    for line in (out + "\n" + err).splitlines():
        line = line.strip()
        if line and " " not in line and not line.lower().startswith("list"):
            avail.add(line)
    picked = [x for x in requested.split("+") if x in avail]
    return "+".join(picked) if picked else None


_OCR_STATE = {"checked": False, "rapid": False}
_OCR_FORCE = "auto"  # auto | rapid | tesseract
_RAPID_LOCAL = threading.local()


def _rapid_ok() -> bool:
    if not _OCR_STATE["checked"]:
        _OCR_STATE["checked"] = True
        try:
            import rapidocr_onnxruntime  # noqa: F401
            _OCR_STATE["rapid"] = True
        except Exception:  # noqa: BLE001
            _OCR_STATE["rapid"] = False
    return _OCR_STATE["rapid"]


def ocr_engine() -> str:
    """OCR 引擎选择：rapid(RapidOCR/PP-OCR onnx，质量优先) > tesseract(兜底) > none。"""
    order = []
    if _OCR_FORCE == "tesseract":
        order = ["tesseract", "rapid"]
    else:
        order = ["rapid", "tesseract"]
    for name in order:
        if name == "rapid" and _rapid_ok():
            return "rapid"
        if name == "tesseract" and have("tesseract"):
            return "tesseract"
    return "none"


def ocr_available(requested: str = "chi_sim+eng") -> bool:
    eng = ocr_engine()
    if eng == "rapid":
        return True
    if eng == "tesseract":
        return ocr_langs(requested) is not None
    return False


def truncate_txt(t: str, n: int) -> str:
    t = (t or "").strip()
    return t if len(t) <= n else t[:n].rstrip() + "…"


def _rapid_ocr(img: Path, min_conf: float = 0.55, max_len: int = 260) -> str:
    """RapidOCR（PP-OCR ONNX）识别：行聚合 + 置信度过滤。每线程一个独立实例。"""
    from rapidocr_onnxruntime import RapidOCR
    eng = getattr(_RAPID_LOCAL, "eng", None)
    if eng is None:
        n_thr = int(os.environ.get("VIDEO_EYE_OCR_THREADS", str(min(2, os.cpu_count() or 4))))
        try:
            eng = RapidOCR(intra_op_num_threads=max(1, n_thr))
        except Exception:  # noqa: BLE001  旧版不支持该参数
            eng = RapidOCR()
        _RAPID_LOCAL.eng = eng
    res, _ = eng(str(img))
    if not res:
        return ""
    items = []
    for box, txt, score in res:
        try:
            score = float(score)
        except (TypeError, ValueError):
            continue
        txt = (txt or "").strip()
        if not txt or score < min_conf:
            continue
        xs = [float(pt[0]) for pt in box]
        ys = [float(pt[1]) for pt in box]
        items.append({"x": sum(xs) / 4.0, "y": sum(ys) / 4.0,
                      "h": max(ys) - min(ys), "txt": txt})
    if not items:
        return ""
    items.sort(key=lambda d: (d["y"], d["x"]))
    lines = []
    for it in items:
        if lines and abs(it["y"] - lines[-1]["y"]) < max(8.0, 0.6 * max(it["h"], lines[-1]["h"])):
            ln = lines[-1]
            ln["items"].append(it)
            ln["y"] = sum(w["y"] for w in ln["items"]) / len(ln["items"])
        else:
            lines.append({"y": it["y"], "h": it["h"], "items": [it]})
    out, seen = [], set()
    for ln in lines:
        parts = [w["txt"] for w in sorted(ln["items"], key=lambda d: d["x"])]
        line = re.sub(r"\s{2,}", " ", " ".join(parts)).strip()
        # 注意：RapidOCR 按检测框输出短语，框间空格有语义（区分不同图标/列），这里保留
        if len(line) < 2 or not re.search(r"[\w\u4e00-\u9fff]", line):
            continue
        if line in seen:
            continue
        seen.add(line)
        out.append(line)
    return truncate_txt(" / ".join(out), max_len)


def clean_ocr_text(raw: str, max_len: int = 160) -> str:
    lines = []
    for ln in raw.splitlines():
        ln = re.sub(r"\s{2,}", " ", ln).strip()
        if len(ln) < 2:
            continue
        if not re.search(r"[\w\u4e00-\u9fff]", ln):
            continue
        if not lines or lines[-1] != ln:
            lines.append(ln)
    txt = " / ".join(lines)
    txt = re.sub(r"[ \t]+", " ", txt).strip()
    return truncate_txt(txt, max_len)


def clean_ocr_tsv(tsv: str, min_conf: float = 55.0, max_len: int = 200) -> str:
    """解析 tesseract TSV，按置信度过滤掉噪点，再按行重组文本。"""
    lines: list[list[tuple[int, str]]] = []
    cur_key = None
    for raw in tsv.splitlines()[1:]:
        parts = raw.split("\t")
        if len(parts) < 12:
            continue
        try:
            conf = float(parts[10])
        except ValueError:
            continue
        word = parts[11].strip()
        if not word or conf < min_conf:
            continue
        key = (parts[1], parts[2], parts[3], parts[4])  # page, block, par, line
        if key != cur_key:
            lines.append([])
            cur_key = key
        lines[-1].append((int(round(conf)), word))

    out, seen = [], set()
    for words in lines:
        ln = " ".join(w for _, w in words).strip()
        ln = re.sub(r"\s{2,}", " ", ln)
        ln = re.sub(r"(?<=[\u4e00-\u9fff，。、！？：；])\s+(?=[\u4e00-\u9fff，。、！？：；])", "", ln)
        if len(ln) < 2 or not re.search(r"[\w\u4e00-\u9fff]", ln):
            continue
        cjk = len(re.findall(r"[\u4e00-\u9fff]", ln))
        alnum = len(re.findall(r"[A-Za-z0-9]", ln))
        if cjk == 0 and alnum / max(1, len(ln)) < 0.6:
            continue
        if ln in seen:
            continue
        seen.add(ln)
        out.append(ln)
    return truncate_txt(" / ".join(out), max_len)


def _ocr_env() -> dict:
    """tesseract 内部用 OpenMP，多进程并发时必须限制为单线程，否则严重抢占甚至卡死。"""
    env = dict(os.environ)
    env["OMP_THREAD_LIMIT"] = "1"
    return env


def _tesseract_ocr(img: Path, lang: str, timeout: int = 25) -> str:
    tess_lang = ocr_langs(lang) or "eng"
    env = _ocr_env()
    rc, out, err = run(["tesseract", str(img), "stdout", "-l", tess_lang, "--psm", "6", "tsv"], timeout=timeout, env=env)
    if rc == 0 and "\t" in out:
        txt = clean_ocr_tsv(out)
        if txt:
            return txt
    if rc != 0:
        return ""
    rc2, out2, _ = run(["tesseract", str(img), "stdout", "-l", tess_lang, "--psm", "6"], timeout=timeout, env=env)
    return clean_ocr_text(out2) if rc2 == 0 else ""


def ocr_image(img: Path, lang: str = "chi_sim+eng", timeout: int = 25) -> str:
    """统一 OCR 入口：RapidOCR 优先，异常时自动降级 tesseract。"""
    if ocr_engine() == "rapid":
        try:
            txt = _rapid_ocr(img)
            if txt:
                return txt
        except Exception:  # noqa: BLE001
            pass
    if have("tesseract"):
        return _tesseract_ocr(img, lang, timeout=timeout)
    return ""


# ---------------------------------------------------------------- 宫格拼图 & 时间码
def draw_tag(im, text: str):
    """在图片左上角画时间码标签。"""
    try:
        from PIL import ImageDraw, ImageFont
        draw = ImageDraw.Draw(im, "RGBA")
        w, h = im.size
        fs = max(14, int(h * 0.06))
        font = None
        for fp in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                   "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
            if os.path.exists(fp):
                try:
                    font = ImageFont.truetype(fp, fs)
                    break
                except Exception:  # noqa: BLE001
                    pass
        if font is None:
            font = ImageFont.load_default()
        pad = max(3, fs // 5)
        try:
            bbox = draw.textbbox((0, 0), text, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        except Exception:  # noqa: BLE001
            tw, th = len(text) * fs // 2, fs
        draw.rectangle([0, 0, tw + pad * 2, th + pad * 2], fill=(0, 0, 0, 180))
        draw.text((pad, pad - 1), text, fill=(255, 255, 255, 255), font=font)
    except Exception:  # noqa: BLE001
        pass


def build_contact_sheet(frames: list[dict], out_path: Path, cols: int = 4, tile_w: int = 400) -> bool:
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return False
    valid = [f for f in frames if f.get("file") and Path(f["file"]).exists()]
    if not valid:
        return False
    cols = max(1, min(cols, len(valid)))
    tile_h = None
    tiles = []
    for f in valid:
        try:
            with Image.open(f["file"]) as im:
                im = im.convert("RGB")
                w, h = im.size
                th = max(1, int(round(tile_w * h / w)))
                im = im.resize((tile_w, th), Image.LANCZOS)
                draw_tag(im, f"[{fmt_ts(f['t'], frac=True)}]")
                tiles.append(im)
                tile_h = th if tile_h is None else tile_h
        except Exception:  # noqa: BLE001
            continue
    if not tiles:
        return False
    th = max(t.size[1] for t in tiles)
    gap = 4
    # 自适应列数：在 2..8 列里淘汰超长边(>3000)后，选最接近 4:3 观感的布局；
    # 并列时取列数更多者（横向宫格更适合逐格查看）
    best = None
    for c in range(2, 9):
        r = math.ceil(len(tiles) / c)
        w = c * tile_w + (c + 1) * gap
        h = r * th + (r + 1) * gap
        if max(w, h) > 3000:
            continue
        score = (abs(w / h - 1.4), -c)
        if best is None or score < best[0]:
            best = (score, c, w, h)
    if best is None:  # 全部超限时退回最长边最小
        for c in range(2, 9):
            r = math.ceil(len(tiles) / c)
            w = c * tile_w + (c + 1) * gap
            h = r * th + (r + 1) * gap
            if best is None or max(w, h) < best[0]:
                best = (max(w, h), c, w, h)
    if best is not None:
        cols, cols_w, cols_h = best[1], best[2], best[3]
    else:
        rows = math.ceil(len(tiles) / cols)
        cols_w = cols * tile_w + (cols + 1) * gap
        cols_h = rows * th + (rows + 1) * gap
    sheet = Image.new("RGB", (cols_w, cols_h), (18, 18, 18))
    for i, t in enumerate(tiles):
        r, c = divmod(i, cols)
        sheet.paste(t, (gap + c * (tile_w + gap), gap + r * (th + gap)))
    sheet.save(out_path, quality=88)
    return True


# ---------------------------------------------------------------- 融合 & 报告
def build_timeline(frames: list[dict], segments: list[dict], ocr_map: dict[int, str], offset: float) -> list[dict]:
    """把语音段与 OCR 归入关键帧时间区间，形成统一时间线。"""
    tl = []
    for i, f in enumerate(frames):
        t = f["t"]
        t_next = frames[i + 1]["t"] if i + 1 < len(frames) else 1e12
        segs = []
        for s in segments:
            ss, se = s["start"] + offset, s["end"] + offset
            mid = (ss + se) / 2
            if t <= mid < t_next:
                segs.append({"start": round(ss, 2), "end": round(se, 2), "text": s["text"],
                             "low_conf": bool(s.get("low_conf"))})
        if i == 0:
            # 首帧包含所有早于它的语音
            for s in segments:
                ss, se = s["start"] + offset, s["end"] + offset
                if se <= t:
                    segs.append({"start": round(ss, 2), "end": round(se, 2), "text": s["text"],
                                 "low_conf": bool(s.get("low_conf"))})
            segs.sort(key=lambda x: x["start"])
        tl.append({
            "index": i,
            "t": round(t, 2),
            "ts": fmt_ts(t, frac=True),
            "frame": f["rel_file"],
            "is_scene_cut": bool(f.get("is_scene")),
            "diff": f.get("diff", 0.0),
            "ocr": ocr_map.get(i, ""),
            "asr": segs,
        })
    return tl


# ---------------------------------------------------------------- 多语言报告
REPORT_LANGS = ("zh", "en")

_I18N = {
    # (zh, en)
    "title": ("视频理解报告", "Video Understanding Report"),
    "status": ("状态", "Status"),
    "duration": ("时长", "Duration"),
    "resolution": ("分辨率", "Resolution"),
    "fps": ("帧率", "FPS"),
    "codec": ("编码", "Codec"),
    "audio": ("音频", "Audio"),
    "no_audio": ("无音轨", "no audio track"),
    "range": ("分析区间", "Analyzed range"),
    "range_note": ("（其余部分未分析）", "(the rest was not analyzed)"),
    "mode": ("分析模式", "Mode"),
    "keyframes": ("关键帧", "keyframes"),
    "speech_segments": ("语音段", "speech segments"),
    "text_frames": ("画面文字帧", "text frames"),
    "trans_lang": ("转写语言", "Transcribed language"),
    "voice_lang": ("语音语言", "Detected voice language"),
    "no_valid_speech": ("（未检测到有效语音段）", "(no usable speech segments)"),
    "no_voice": ("语音: 未检测到人声（静音/纯音乐）", "Speech: no human voice detected (silent/music only)"),
    "elapsed": ("耗时", "Elapsed"),
    "generated": ("生成时间", "Generated at"),
    "warnings": ("警告", "Warnings"),
    "reading_guide": ("给 AI 的阅读指引：先看下方 `contact_sheet.jpg` 全片总览，再按时间线定位。需要看细节时打开 `frames/` 中对应帧（帧号与时间码见时间线）。",
                      "Reading guide for AI: start with the `contact_sheet.jpg` overview below, then locate moments via the timeline. Open the matching `frames/frame_XXX_*.jpg` when you need detail."),
    "overview": ("速览", "Overview"),
    "cuts": ("场景切换点", "scene cuts"),
    "keyframes_unit": ("关键帧", "keyframes"),
    "speech_unit": ("语音段", "speech segments"),
    "text_unit": ("出现画面文字的帧", "frames with on-screen text"),
    "repeated_text": ("反复出现的画面文字", "Recurring on-screen text"),
    "persistent_ui": ("常驻界面文字（导航/状态栏等，非内容）", "Persistent UI text (nav/status bar etc., not content)"),
    "sparse_note": ("注意: 转写语音仅占音轨的", "Note: transcribed speech covers only"),
    "sparse_tail": ("，可能有背景音乐/环境音盖过人声导致漏识别；口播内容请以画面字幕为准",
                    "of the audio track; background music/noise may have masked speech - trust on-screen captions over ASR"),
    "timeline": ("内容时间线", "Content timeline"),
    "no_frames": ("（无画面帧：纯音频输入或视频流不可用；语音见文末完整转写）",
                  "(no video frames: audio-only input or broken video stream; see full transcript at the end)"),
    "scene_cut": ("场景切换", "scene cut"),
    "frame": ("帧", "Frame"),
    "ocr_same": ("画面文字: （同上一帧）", "On-screen text: (same as previous frame)"),
    "ocr_label": ("画面文字", "On-screen text"),
    "speech_label": ("语音", "Speech"),
    "low_conf": ("（低置信，仅供参考）", "(low confidence, treat with caution)"),
    "no_text_speech": ("（无文字/语音内容，画面见", "(no text/speech content here; see frame"),
    "keyframe_label": ("关键帧", "Keyframe"),
    "index": ("关键帧索引", "Keyframe index"),
    "time": ("时间", "Time"),
    "file": ("文件", "File"),
    "diff": ("帧间差异", "Frame diff"),
    "is_cut": ("场景切点", "Scene cut"),
    "yes": ("是", "Y"),
    "same": ("同上", "same"),
    "full_transcript": ("完整语音转写", "Full speech transcript"),
    "trans_unavailable": ("（转写不可用:", "(transcription unavailable:"),
    "no_speech_content": ("（无语音内容或音轨为空）", "(no speech content, or the audio track is empty)"),
    "files": ("文件清单", "Output files"),
    "f_report": ("本报告", "this report"),
    "f_json": ("机器可读结构化数据", "machine-readable structured data"),
    "f_sheet": ("关键帧宫格总览（带时间码）", "contact sheet of keyframes with timecodes"),
    "f_frames": ("关键帧原图", "keyframe images"),
    "f_srt": ("语音字幕", "speech subtitles"),
}

def T(key: str, lang: str = "zh") -> str:
    zh, en = _I18N[key]
    return zh if lang != "en" else en


def _pct(x: float, lang: str = "zh") -> str:
    return f"{x:.0%}"


def top_keywords(timeline: list[dict], top: int = 8) -> tuple[list[str], list[str]]:
    """从各帧 OCR 文本里找反复出现的短语。
    返回 (内容关键词, 常驻界面文字)。判定：
    - 短语按去空格归一化聚合（各帧写法常有空格差异）；
    - 若短语含 >=2 个出现在过半有文字帧的 token（如 首页/去赚钱/同城/商城），
      或整条短语出现在过半帧中，则视为持久 UI（导航栏/状态栏），单独列出。"""
    from collections import Counter

    def norm(ph: str) -> str:
        return re.sub(r"\s+", "", ph)

    n_ocr = 0
    phrase_cnt: Counter = Counter()      # norm -> (出现帧数, 最常见原写法)
    token_frames: Counter = Counter()    # token -> 出现帧数
    raw_repr: dict[str, Counter] = {}
    for it in timeline:
        if not it.get("ocr"):
            continue
        n_ocr += 1
        seen_p, seen_t = set(), set()
        for ph in it["ocr"].split(" / "):
            ph = ph.strip()
            if 2 <= len(ph) <= 16 and re.search(r"[\u4e00-\u9fffA-Za-z]", ph):
                k = norm(ph)
                if k not in seen_p:
                    seen_p.add(k)
                    phrase_cnt[k] += 1
                    raw_repr.setdefault(k, Counter())[ph] += 1
                for tk in re.split(r"\s+", ph):
                    tk = tk.strip()
                    if 2 <= len(tk) <= 10 and re.search(r"[\u4e00-\u9fffA-Za-z]", tk) and tk not in seen_t:
                        seen_t.add(tk)
                        token_frames[tk] += 1
    ui_thr = max(2, int(round(n_ocr * 0.45)))  # OCR 有漏检波动，0.45 即可捕捉导航类
    content, ui = [], []
    for k, v in phrase_cnt.most_common():
        if v < 2:
            continue
        ph = raw_repr[k].most_common(1)[0][0]
        toks = [t for t in re.split(r"\s+", ph) if len(t) >= 2 and re.search(r"[\u4e00-\u9fffA-Za-z]", t)]
        hi_tok = sum(1 for t in toks if token_frames.get(t, 0) >= ui_thr)
        is_ui = v >= max(3, int(round(n_ocr * 0.5))) or (len(toks) >= 2 and hi_tok >= 2)
        (ui if is_ui else content).append(ph)
        if len(content) >= top and len(ui) >= 6:
            break
    return content[:top], ui[:6]


def render_report(meta: dict, probe: dict, frames: list[dict], timeline: list[dict],
                  trans: dict, ocr_used: bool, warnings: list[str], status: str,
                  report_lang: str = "zh") -> str:
    L = []
    A = L.append
    lg = report_lang if report_lang in REPORT_LANGS else "zh"
    zh_mode = lg == "zh"
    stem = Path(meta["input"]).name
    A(f"# {T('title', lg)} · {stem}")
    A("")
    warn_n = f"（{T('warnings', lg)} {len(warnings)}）" if zh_mode else f" ({T('warnings', lg)}: {len(warnings)})"
    A(f"- {T('status', lg)}: **{status}**" + (warn_n if warnings else ""))
    dur = f"{T('duration', lg)}: {fmt_ts(probe['duration'])}（{probe['duration']:.1f}s）" if zh_mode else f"{T('duration', lg)}: {fmt_ts(probe['duration'])} ({probe['duration']:.1f}s)"
    A(f"- {dur} | {T('resolution', lg)}: {probe['width']}x{probe['height']} | {T('fps', lg)}: {probe['fps']} | {T('codec', lg)}: {probe['vcodec']}"
      + (f" | {T('audio', lg)}: {probe['acodec']} {probe['audio_channels']}ch" if probe['has_audio'] else f" | {T('no_audio', lg)}"))
    if meta.get("start", 0) > 0.05 or meta.get("end", probe["duration"]) < probe["duration"] - 0.05:
        A(f"- {T('range', lg)}: {fmt_ts(meta['start'], True)} → {fmt_ts(meta['end'], True)} {T('range_note', lg)}")
    lang_txt = ""
    if trans.get("segments") and trans.get("language"):
        lang_txt = f" | {T('trans_lang', lg)}: {trans.get('language')}({trans.get('language_prob')})"
    elif trans.get("language") and (trans.get("language_prob") or 0) >= 0.5:
        lang_txt = f" | {T('voice_lang', lg)}: {trans.get('language')}({trans.get('language_prob')}) {T('no_valid_speech', lg)}"
    elif probe["has_audio"] and not trans.get("error"):
        lang_txt = f" | {T('no_voice', lg)}"
    unit = "张" if zh_mode else ""
    A(f"- {T('mode', lg)}: {meta['mode']} | {T('keyframes', lg)}: {len(frames)}{unit} | {T('speech_segments', lg)}: {len(trans.get('segments', []))} | {T('text_frames', lg)}: {sum(1 for t in timeline if t['ocr'])}{unit}" + lang_txt)
    # 语音稀疏提示：有人声音轨但转写占比过低 → 可能 BGM/环境音盖过人声
    if trans.get("segments") and probe["has_audio"] and not trans.get("error") and not trans.get("silent"):
        ana_dur = max(0.1, meta.get("end", probe["duration"]) - meta.get("start", 0.0))
        spk = sum(x["end"] - x["start"] for x in trans["segments"]) / ana_dur
        if spk < 0.15:
            if zh_mode:
                A(f"- {T('sparse_note', lg)} {spk:.0%}{T('sparse_tail', lg)}")
            else:
                A(f"- {T('sparse_note', lg)} {spk:.0%} {T('sparse_tail', lg)}")
    A(f"- {T('elapsed', lg)}: {meta['elapsed']}s | {T('generated', lg)}: {meta['generated_at']}")
    if warnings:
        A(f"- {T('warnings', lg)}: " + "；".join(warnings))
    A("")
    A("> " + T('reading_guide', lg))
    A("")
    A(f"## {T('overview', lg)}")
    A("")
    n_cut = sum(1 for t in timeline if t["is_scene_cut"])
    if zh_mode:
        A(f"- {T('cuts', lg)} {n_cut} 个 / {T('keyframes_unit', lg)} {len(frames)} 张 / {T('speech_unit', lg)} {len(trans.get('segments', []))} 段 / {T('text_unit', lg)} {sum(1 for t in timeline if t['ocr'])} 张")
    else:
        A(f"- {n_cut} {T('cuts', lg)} / {len(frames)} {T('keyframes_unit', lg)} / {len(trans.get('segments', []))} {T('speech_unit', lg)} / {sum(1 for t in timeline if t['ocr'])} {T('text_unit', lg)}")
    kws, ui_kws = top_keywords(timeline)
    sep = "、" if zh_mode else ", "
    if kws:
        A(f"- {T('repeated_text', lg)}: " + sep.join(kws))
    if ui_kws:
        A(f"- {T('persistent_ui', lg)}: " + sep.join(ui_kws))
    A("")
    A(f"## {T('timeline', lg)}")
    A("")
    if not timeline:
        A(T("no_frames", lg))
    prev_ocr = None
    for item in timeline:
        tag = f" · {T('scene_cut', lg)}" if item["is_scene_cut"] else ""
        A(f"### [{item['ts']}] {T('frame', lg)} {item['index']}{tag}")
        if item["ocr"]:
            if item["ocr"] == prev_ocr:
                A(f"- {T('ocr_same', lg)}")
            else:
                A(f"- {T('ocr_label', lg)}: {item['ocr']}")
                prev_ocr = item["ocr"]
        if item["asr"]:
            for s in item["asr"]:
                flag = f" {T('low_conf', lg)}" if s.get("low_conf") else ""
                rng = f"{fmt_ts(s['start'])} - {fmt_ts(s['end'])}" if s["end"] - s["start"] > 0.6 else fmt_ts(s["start"])
                A(f"- {T('speech_label', lg)} [{rng}]: {s['text']}{flag}")
        if not item["ocr"] and not item["asr"]:
            A(f"- {T('no_text_speech', lg)} `{item['frame']}`）" if zh_mode else f"- {T('no_text_speech', lg)} `{item['frame']}`)")
        A(f"- {T('keyframe_label', lg)}: `{item['frame']}`")
        A("")
    A(f"## {T('index', lg)}")
    A("")
    A(f"| {T('frame', lg)} | {T('time', lg)} | {T('file', lg)} | {T('diff', lg)} | {T('is_cut', lg)} | {T('ocr_label', lg)} |")
    A("|---|---|---|---|---|---|")
    prev_cell = None
    for item in timeline:
        ocr_cell = (item["ocr"] or "")[:60]
        cell = T("same", lg) if (ocr_cell and ocr_cell == prev_cell) else ocr_cell
        if ocr_cell:
            prev_cell = ocr_cell
        A(f"| {item['index']} | {item['ts']} | `{item['frame']}` | {item['diff']} | {T('yes', lg) if item['is_scene_cut'] else ''} | {cell} |")
    A("")
    A(f"## {T('full_transcript', lg)}")
    A("")
    if trans.get("segments"):
        off = meta.get("start", 0.0) or 0.0
        for s in trans["segments"]:
            flag = f" {T('low_conf', lg)}" if s.get("low_conf") else ""
            A(f"- [{fmt_ts(s['start'] + off, True)} - {fmt_ts(s['end'] + off, True)}] {s['text']}{flag}")
    elif trans.get("error"):
        A(f"{T('trans_unavailable', lg)} {trans['error']}）" if zh_mode else f"{T('trans_unavailable', lg)} {trans['error']})")
    else:
        A(T("no_speech_content", lg))
    A("")
    A(f"## {T('files', lg)}")
    A("")
    A(f"- `report.md` {T('f_report', lg)}")
    A(f"- `timeline.json` {T('f_json', lg)}")
    if frames:
        A(f"- `contact_sheet.jpg` {T('f_sheet', lg)}")
        A(f"- `frames/` {T('f_frames', lg)}")
    if trans.get("segments"):
        A(f"- `transcript.srt` {T('f_srt', lg)}")
    A("")
    return "\n".join(L)


# ---------------------------------------------------------------- 主流程
def out_dir_for(input_path: Path, out_root: Path | None, multi: bool) -> Path:
    stem = re.sub(r"[^\w\-.\u4e00-\u9fff]+", "_", input_path.stem)[:60] or "video"
    if out_root is None:
        base = Path.cwd() / "video_eye_out"
        return base / stem
    return out_root / stem if multi else out_root


def manifest_key(probe: dict, meta: dict, args) -> str:
    return json.dumps({
        "size": probe["size"], "dur": probe["duration"], "w": probe["width"], "h": probe["height"],
        "mode": meta["mode"], "model": meta["model"], "lang": meta["lang"],
        "max_frames": meta["max_frames"], "no_audio": meta["no_audio"], "no_ocr": meta["no_ocr"],
        "start": meta["start"], "end": meta["end"], "frame_width": meta["frame_width"],
        "ocr_lang": getattr(args, "ocr_lang", ""), "prompt": getattr(args, "initial_prompt", None),
        "report_lang": getattr(args, "report_lang", "zh"),
        "ocr_engine": ocr_engine(), "version": VERSION,
    }, sort_keys=True, ensure_ascii=False)


def process(input_arg: str, args, multi: bool) -> dict:
    """处理单个输入。返回 {output_dir, report, status, elapsed, error?}"""
    t_start = time.time()
    warnings: list[str] = []

    # 1) 解析 / 下载输入
    src = Path(input_arg).expanduser()
    if str(input_arg).startswith(("http://", "https://")):
        dl_dir = Path(args.download_dir or (Path.cwd() / "video_eye_downloads"))
        src = download_url(input_arg, dl_dir, timeout=args.timeout)
    if not src.exists() or not src.is_file():
        raise ProbeError(f"输入文件不存在: {src}")

    probe = ffprobe(src)
    out_dir = out_dir_for(src, Path(args.out).expanduser() if args.out else None, multi)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 2) 参数归一
    mode = args.mode
    start = max(0.0, args.start or 0.0)
    end = args.end if (args.end and args.end > start) else probe["duration"]
    end = min(end, probe["duration"])
    if end <= start:
        raise ProbeError(f"无效的时间范围 start={start} end={end} (时长 {probe['duration']})")
    max_frames = args.max_frames or MODE_DEFAULTS[mode]["max_frames"]

    meta = {
        "input": str(src), "input_arg": input_arg, "mode": mode, "model": args.model,
        "lang": args.lang, "max_frames": max_frames,
        "no_audio": bool(args.no_audio), "no_ocr": bool(args.no_ocr),
        "start": round(start, 2), "end": round(end, 2),
        "frame_width": args.frame_width, "version": VERSION,
        "elapsed": 0.0, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    # 3) 缓存命中判断
    manifest_path = out_dir / "manifest.json"
    report_path = out_dir / "report.md"
    key = manifest_key(probe, meta, args)
    if not args.force and manifest_path.exists() and report_path.exists():
        try:
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            if old.get("key") == key:
                return {"output_dir": str(out_dir), "report": str(report_path), "status": old.get("status", "ok"),
                        "elapsed": 0.0, "cached": True,
                        "report_lang": getattr(args, "report_lang", "zh")}
        except Exception:  # noqa: BLE001
            pass

    frames_dir = out_dir / "frames"
    tmp_dir = out_dir / ".tmp"
    if frames_dir.exists():
        shutil.rmtree(frames_dir, ignore_errors=True)
    shutil.rmtree(tmp_dir, ignore_errors=True)
    frames_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    # 4) 语音转写 + 帧候选，两路并行
    trans: dict = {"segments": [], "language": None}
    segments: list[dict] = []
    tpool = cf.ThreadPoolExecutor(max_workers=max(2, args.workers))

    def _audio_job():
        if args.no_audio or not probe["has_audio"]:
            return None
        wav = tmp_dir / "audio.wav"
        if not extract_audio(src, wav, start, end - start, timeout=args.timeout):
            return {"segments": [], "error": "音轨抽取失败"}
        if args.keep_audio:
            shutil.copyfile(wav, out_dir / "audio.wav")
        return transcribe(wav, args.model, args.lang, timeout=args.timeout,
                          prompt=args.initial_prompt, log=args.log)

    audio_fut = tpool.submit(_audio_job) if (not args.no_audio and probe["has_audio"]) else None

    # 帧候选（批量单次解码 -> 选关键帧 -> 落盘）
    frames: list[dict] = []
    if probe["has_video"]:
        step = schedule_params(start, end, mode, max_frames)
        cand_dir = tmp_dir / "cand"
        cand_dir.mkdir(parents=True, exist_ok=True)
        cands = extract_candidates_batch(src, start, end - start, step, cand_dir,
                                         args.frame_width, args.timeout)
        if cands is None:
            warnings.append("批量抽帧不可用，降级为逐帧 seek")
            cands = extract_candidates_seek(src, start, end, step, tmp_dir, args.timeout, args.workers)
        good = []
        for c in cands:
            img = small_rgb(c["path"])
            if img is not None:
                good.append({**c, "img": img})
        if not good:
            warnings.append("全部候选帧抽取失败（视频流可能异常）")
        picked = select_frames(good, max_frames, step, end - start) if good else []
        for j, item in enumerate(picked):
            t = item["t"]
            rel = f"frames/{frame_name(j, t)}"
            dst = out_dir / rel
            try:
                shutil.copyfile(item["cand"]["path"], dst)
            except Exception as e:  # noqa: BLE001
                warnings.append(f"关键帧 {j} 写入失败: {type(e).__name__}")
                continue
            frames.append({"index": j, "t": t, "file": str(dst), "rel_file": rel,
                           "is_scene": item["is_scene"], "diff": item["diff"]})

    # 收音频结果
    if audio_fut is not None:
        try:
            trans = audio_fut.result(timeout=args.timeout + 120) or {"segments": [], "error": "无结果"}
        except Exception as e:  # noqa: BLE001
            trans = {"segments": [], "error": f"转写任务异常: {type(e).__name__}: {str(e)[:120]}"}
    try:
        tpool.shutdown(wait=False, cancel_futures=True)
    except Exception:  # noqa: BLE001
        pass
    if trans.get("error"):
        warnings.append(trans["error"])
    if trans.get("warning"):
        warnings.append(trans["warning"])
    segments = trans.get("segments", [])

    # 5) OCR：转写完成后再做（RapidOCR 2 并发×2 线程恰好吃满 4 核，与转写并行会互相拖慢）
    ocr_map: dict[int, str] = {}
    if not args.no_ocr and frames:
        if not ocr_available(args.ocr_lang):
            warnings.append("OCR 不可用（未安装 RapidOCR 且 tesseract/语言包缺失），跳过画面文字")
        else:
            # 画面相同的相邻关键帧只 OCR 一次（结果复用到组内），大幅减少 OCR 次数
            ocr_groups = group_similar_frames(frames)
            ocr_limit = OCR_MAX_BY_MODE.get(mode, 10)
            if len(ocr_groups) > ocr_limit:
                step_g = (len(ocr_groups) - 1) / (ocr_limit - 1)
                ocr_groups = [ocr_groups[round(k * step_g)] for k in range(ocr_limit)]
            ocr_targets = {g[0]: g for g in ocr_groups}  # 组首帧 -> 组内全部帧
            n_ocr_workers = 2 if ocr_engine() == "rapid" else min(3, args.workers)
            with cf.ThreadPoolExecutor(max_workers=max(1, min(n_ocr_workers, len(ocr_targets)))) as ex:
                futs = {i0: ex.submit(ocr_image, Path(frames[i0]["file"]), args.ocr_lang)
                        for i0 in ocr_targets}
                for i0, fu in futs.items():
                    try:
                        txt = fu.result(timeout=args.timeout)
                    except Exception:  # noqa: BLE001
                        txt = ""
                    if txt:
                        for j in ocr_targets.get(i0, [i0]):
                            ocr_map[j] = txt

    # 6) 时间线融合
    timeline = build_timeline(frames, segments, ocr_map, offset=start) if frames else []

    # 7) 宫格拼图
    sheet_path = out_dir / "contact_sheet.jpg"
    sheet_ok = build_contact_sheet(frames, sheet_path) if frames else False
    if frames and not sheet_ok:
        warnings.append("宫格拼图生成失败")

    # 8) SRT
    srt_path = out_dir / "transcript.srt"
    if segments:
        srt = make_srt([{"start": s["start"] + start, "end": s["end"] + start, "text": s["text"]} for s in segments])
        srt_path.write_text(srt, encoding="utf-8")
    elif srt_path.exists():
        srt_path.unlink()

    # 9) 状态 & 报告
    status = "ok"
    if warnings:
        status = "partial"
    if not frames and args.no_audio:
        status = "partial"

    elapsed = round(time.time() - t_start, 2)
    meta["elapsed"] = elapsed
    meta["status"] = status
    meta["warnings"] = warnings
    meta["ocr_used"] = bool(ocr_map)
    meta["contact_sheet"] = str(sheet_path) if sheet_ok else None

    rlang = getattr(args, "report_lang", "zh")
    meta["report_lang"] = rlang
    report = render_report(meta, probe, frames, timeline, trans, bool(ocr_map), warnings, status, report_lang=rlang)
    report_path.write_text(report, encoding="utf-8")

    kws_content, kws_ui = top_keywords(timeline)
    timeline_json = {
        "meta": meta,
        "probe": probe,
        "transcript": {
            "language": trans.get("language"),
            "language_prob": trans.get("language_prob"),
            "model": trans.get("model"),
            "segments": segments,
            "error": trans.get("error"),
            "silent": bool(trans.get("silent", False)),
        },
        "timeline": timeline,
        "contact_sheet": str(sheet_path) if sheet_ok else None,
        "frames": [{"index": f["index"], "t": round(f["t"], 2), "ts": fmt_ts(f["t"], True),
                    "file": f["rel_file"], "is_scene_cut": bool(f.get("is_scene")),
                    "diff": f.get("diff", 0.0)} for f in frames],
        "keywords": kws_content,
        "persistent_ui": kws_ui,
        "warnings": warnings,
        "status": status,
    }
    (out_dir / "timeline.json").write_text(json.dumps(timeline_json, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest_path.write_text(json.dumps({"key": key, "status": status}, ensure_ascii=False), encoding="utf-8")
    shutil.rmtree(tmp_dir, ignore_errors=True)

    return {"output_dir": str(out_dir), "report": str(report_path), "status": status,
            "elapsed": elapsed, "cached": False, "frames": len(frames),
            "segments": len(segments), "warnings": warnings, "report_lang": rlang}


# ---------------------------------------------------------------- CLI
# ================================================================ 实时视觉：look / watch
def _jpeg_frames(pipe, deadline: float | None = None):
    """从 ffmpeg image2pipe(mjpeg) 管道逐帧产出 JPEG 字节；deadline 到点即停（不挂死）。"""
    import select
    buf = b""
    while True:
        if deadline is not None and time.time() >= deadline:
            return
        try:
            r, _, _ = select.select([pipe], [], [], 0.4)
        except Exception:  # noqa: BLE001
            return
        if not r:
            continue
        try:
            chunk = os.read(pipe.fileno(), 65536)
        except Exception:  # noqa: BLE001
            break
        if not chunk:
            break
        buf += chunk
        while True:
            a = buf.find(b"\xff\xd8")
            if a < 0:
                buf = b""
                break
            b = buf.find(b"\xff\xd9", a + 2)
            if b < 0:
                buf = buf[a:]
                break
            yield buf[a:b + 2]
            buf = buf[b + 2:]


def _img_diff(cur, prev) -> float:
    try:
        import numpy as np
        return float(np.mean(np.abs(cur - prev)))
    except Exception:  # noqa: BLE001
        return 0.0


def _is_url(s: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", s))


def cmd_look(argv: list[str]) -> int:
    """瞬看：在指定时刻立即取帧 + 识别画面文字（亚秒级），输出帧路径供 AI 直接看图。"""
    ap = argparse.ArgumentParser(
        prog="video_eye.py look",
        description="瞬看：抽取指定时刻的帧并识别画面文字（亚秒级），输出帧路径给 AI 直接看")
    ap.add_argument("input", help="视频文件或 URL")
    ap.add_argument("--at", action="append", type=float, required=True, metavar="SEC", help="时刻(秒)，可多次指定")
    ap.add_argument("--out", default=None, help="输出目录（默认 ./video_eye_out/look_<名字>）")
    ap.add_argument("--width", type=int, default=960, help="帧宽度上限（默认 960）")
    ap.add_argument("--no-ocr", action="store_true")
    ap.add_argument("--ocr-engine", default="auto", choices=["auto", "rapid", "tesseract"])
    ap.add_argument("--ocr-lang", default="chi_sim+eng")
    ap.add_argument("--print", dest="print_mode", default="md", choices=["md", "json", "quiet"])
    ap.add_argument("--report-lang", default="zh", choices=list(REPORT_LANGS))
    a = ap.parse_args(argv)

    global _OCR_FORCE
    _OCR_FORCE = a.ocr_engine
    t0 = time.time()
    try:
        src = Path(a.input).expanduser()
        if _is_url(a.input):
            src = download_url(a.input, Path.cwd() / "video_eye_downloads", timeout=600)
        if not src.exists() or not src.is_file():
            print(f"[look] 输入不存在: {src}", file=sys.stderr)
            return 2
        probe = ffprobe(src)
    except (ProbeError, RuntimeError) as e:
        print(f"[look] {e}", file=sys.stderr)
        return 2

    safe = re.sub(r"[^\w\-.\u4e00-\u9fff]+", "_", src.stem)[:50] or "video"
    out = Path(a.out).expanduser() if a.out else (Path.cwd() / "video_eye_out" / f"look_{safe}")
    (out / "frames").mkdir(parents=True, exist_ok=True)
    do_ocr = (not a.no_ocr) and ocr_available(a.ocr_lang)
    results = []
    for i, t in enumerate(a.at):
        tt = min(max(0.0, t), max(0.0, probe["duration"] - 0.05))
        fp = out / "frames" / f"look_{i:02d}_{tt:09.3f}.jpg"
        ok = grab_frame(src, tt, fp, width=a.width, quality=2)
        ocr_txt = ocr_image(fp, a.ocr_lang) if (ok and do_ocr) else ""
        results.append({"index": i, "t": round(tt, 3), "ts": fmt_ts(tt, True),
                        "frame": str(fp) if ok else None, "ocr": ocr_txt, "ok": ok})
    el = round(time.time() - t0, 2)
    if a.print_mode == "json":
        print(json.dumps({"input": str(src), "duration": probe["duration"],
                          "elapsed": el, "results": results}, ensure_ascii=False, indent=2))
    elif a.print_mode == "md":
        lg = a.report_lang
        head = "瞬看" if lg == "zh" else "look"
        ocr_l = "文字" if lg == "zh" else "Text"
        none_l = "（未识别到）" if lg == "zh" else "(nothing recognized)"
        fail_l = "抽帧失败" if lg == "zh" else "frame grab failed"
        print(f"[{head}] {src.name} · {probe['width']}x{probe['height']} · {fmt_ts(probe['duration'])} · {el}s")
        for r in results:
            if not r["ok"]:
                print(f"- {r['ts']} {fail_l}")
                continue
            print(f"- {r['ts']}  {r['frame']}")
            if r["ocr"]:
                print(f"    {ocr_l}: {r['ocr']}")
            elif do_ocr:
                print(f"    {ocr_l}: {none_l}")
    return 0 if all(r["ok"] for r in results) else 3


def _kill_proc_group(p: subprocess.Popen | None) -> None:
    """强制结束 ffmpeg 整个进程组，避免父进程异常退出后残留孤儿进程。"""
    if p is None:
        return
    try:
        os.killpg(os.getpgid(p.pid), signal.SIGKILL)
    except Exception:  # noqa: BLE001
        try:
            p.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        p.wait(timeout=2)
    except Exception:  # noqa: BLE001
        pass


def _watch_asr(src: str, emit, stop: threading.Event, a) -> None:
    """watch 的实时语音支线：2s 分块，能量门限过滤静音，whisper 增量转写。"""
    try:
        from faster_whisper import WhisperModel
        import numpy as np
    except Exception:  # noqa: BLE001
        return
    try:
        model = WhisperModel(a.model, device="cpu", compute_type="int8", download_root=MODELS_DIR,
                             local_files_only=model_ready(a.model), cpu_threads=2)
    except Exception:  # noqa: BLE001
        return
    try:
        from opencc import OpenCC
        cc = OpenCC("t2s")
    except Exception:  # noqa: BLE001
        cc = None
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    if a.max_seconds > 0:
        cmd += ["-t", f"{a.max_seconds:.2f}"]
    cmd += ["-i", src, "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             bufsize=0, start_new_session=True)
    except Exception:  # noqa: BLE001
        return
    chunk_n = 32000  # 2s @16k
    buf = b""
    t_a = 0.0
    try:
        while not stop.is_set():
            data = p.stdout.read(16384)
            if not data:
                break
            buf += data
            while len(buf) >= chunk_n * 2:
                raw = buf[:chunk_n * 2]
                buf = buf[chunk_n * 2:]
                a16 = np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0
                rms = float(np.sqrt(np.mean(a16.astype("float64") ** 2))) if a16.size else 0.0
                t_now = t_a
                t_a += chunk_n / 16000.0
                if rms < 0.006:  # ~-44dBFS 以下视为静音
                    continue
                try:
                    segs, info = model.transcribe(
                        a16, language=None if a.lang in ("auto", "", None) else a.lang,
                        vad_filter=False, beam_size=1, condition_on_previous_text=False,
                        temperature=0.0, without_timestamps=True)
                    txt = " ".join((sg.text or "").strip() for sg in segs).strip()
                    if txt and cc is not None and getattr(info, "language", None) == "zh":
                        txt = cc.convert(txt)
                except Exception:  # noqa: BLE001
                    txt = ""
                if txt:
                    emit({"type": "asr", "t": round(t_now, 2), "asr": txt})
    finally:
        _kill_proc_group(p)


def cmd_watch(argv: list[str]) -> int:
    """实时视觉：持续观看视频流/文件，按时间轴增量输出画面变化与画面文字事件（NDJSON）。"""
    ap = argparse.ArgumentParser(
        prog="video_eye.py watch",
        description="实时视觉：持续观看视频流/文件，按时间增量输出画面变化与文字事件(NDJSON)，可同时实时转写语音")
    ap.add_argument("input", help="视频文件或流地址 (rtmp/rtsp/http/hls/udp)")
    ap.add_argument("--interval", type=float, default=1.0, help="抽帧间隔秒（默认 1.0）")
    ap.add_argument("--max-seconds", type=float, default=0, help="最多看多少秒（0=到结束）")
    ap.add_argument("--out", default=None, help="输出目录（默认 ./video_eye_out/watch）")
    ap.add_argument("--width", type=int, default=640, help="帧宽度上限（默认 640）")
    ap.add_argument("--ocr-every", type=float, default=0, help="每隔 N 秒强制 OCR 一次（默认只在画面变化时 OCR）")
    ap.add_argument("--change-thr", type=float, default=0.03, help="画面变化阈值（默认 0.03）")
    ap.add_argument("--no-ocr", action="store_true")
    ap.add_argument("--asr", action="store_true", help="同时实时转写音频（2s 分块，开销大）")
    ap.add_argument("--model", default="base", help="实时转写用 whisper 模型（默认 base）")
    ap.add_argument("--lang", default="auto")
    ap.add_argument("--ocr-engine", default="auto", choices=["auto", "rapid", "tesseract"])
    ap.add_argument("--ocr-lang", default="chi_sim+eng")
    ap.add_argument("--print", dest="print_mode", default="ndjson", choices=["ndjson", "md", "quiet"])
    ap.add_argument("--report-lang", default="zh", choices=list(REPORT_LANGS))
    a = ap.parse_args(argv)

    global _OCR_FORCE
    _OCR_FORCE = a.ocr_engine
    src = a.input
    if not _is_url(src):
        p = Path(src).expanduser()
        if not p.exists() or not p.is_file():
            print(f"[watch] 输入不存在: {p}", file=sys.stderr)
            return 2
        src = str(p)
        try:
            ffprobe(p)
        except ProbeError as e:
            print(f"[watch] {e}", file=sys.stderr)
            return 2

    out = Path(a.out).expanduser() if a.out else (Path.cwd() / "video_eye_out" / "watch")
    (out / "frames").mkdir(parents=True, exist_ok=True)
    events_path = out / "events.ndjson"
    ev_f = open(events_path, "w", encoding="utf-8")
    lock = threading.Lock()
    seq = [0]

    def emit(ev: dict) -> None:
        with lock:
            seq[0] += 1
            ev = {"seq": seq[0], **ev}
            line = json.dumps(ev, ensure_ascii=False)
            if a.print_mode == "ndjson":
                print(line, flush=True)
            elif a.print_mode == "md":
                lg = a.report_lang
                asr_l = "语音" if lg == "zh" else "Speech"
                chg_l = "画面变化" if lg == "zh" else "Visual change"
                txt_l = "文字" if lg == "zh" else "Text"
                none_l = "（无）" if lg == "zh" else "(none)"
                if ev.get("type") == "asr":
                    print(f"[{fmt_ts(ev['t'], True)}] {asr_l}: {ev['asr']}", flush=True)
                elif ev.get("type") == "frame" and ev.get("changed"):
                    print(f"[{fmt_ts(ev['t'], True)}] {chg_l} diff={ev.get('diff')} {txt_l}: {ev.get('ocr') or none_l}", flush=True)
            ev_f.write(line + "\n")
            ev_f.flush()

    is_live = _is_url(src)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats"]
    # 直播源不设输入侧 -t（流提前结束会挂住），也不用 fps 滤镜（PTS 不稳定会拖慢首帧）
    if not is_live and a.max_seconds > 0:
        cmd += ["-t", f"{a.max_seconds + a.interval:.2f}"]
    vf = f"fps=1/{a.interval}," if not is_live else ""
    cmd += ["-i", src, "-an", "-vf", f"{vf}scale='min({a.width},iw)':-2",
            "-q:v", "3", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
    try:
        vp = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              bufsize=0, start_new_session=True)
    except Exception as e:  # noqa: BLE001
        print(f"[watch] 启动 ffmpeg 失败: {e}", file=sys.stderr)
        return 1

    do_ocr = (not a.no_ocr) and ocr_available(a.ocr_lang)
    from PIL import Image  # noqa: F401
    import numpy as np  # noqa: F401

    asr_stop = threading.Event()
    asr_thread = None
    if a.asr:
        asr_thread = threading.Thread(target=_watch_asr, args=(src, emit, asr_stop, a), daemon=True)
        asr_thread.start()

    # 外部 SIGTERM/SIGINT 也走 finally，清理 ffmpeg 进程组
    def _on_signal(signum, _frame):
        raise KeyboardInterrupt

    old_handlers = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            old_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)
        except Exception:  # noqa: BLE001
            pass

    prev = None
    last_ocr_t = -1e9
    k = -1
    t_wall = time.time()
    deadline = (t_wall + a.max_seconds) if (is_live and a.max_seconds > 0) else None
    last_pick = -1e9
    try:
        for jpg in _jpeg_frames(vp.stdout, deadline):
            now = time.time()
            # 直播源按墙钟节流，避免高帧率流撑爆管道
            if is_live and (now - last_pick) < a.interval:
                continue
            last_pick = now
            k += 1
            t = round(now - t_wall, 2) if is_live else k * a.interval
            try:
                img = Image.open(io.BytesIO(jpg)).convert("RGB")
                small = np.asarray(img.resize((64, 36), Image.BILINEAR), dtype="float32") / 255.0
            except Exception:  # noqa: BLE001
                continue
            d = 1.0 if prev is None else _img_diff(small, prev)
            prev = small
            changed = (k == 0) or (d >= a.change_thr)
            ev = {"type": "frame", "t": round(t, 2), "wall": round(now - t_wall, 2),
                  "diff": round(d, 4), "changed": bool(changed)}
            need_ocr = changed or (a.ocr_every > 0 and (t - last_ocr_t) >= a.ocr_every)
            if need_ocr and do_ocr:
                fp = out / "frames" / f"watch_{t:08.2f}.jpg"
                try:
                    fp.write_bytes(jpg)
                    latest = out / "latest.jpg"
                    shutil.copyfile(fp, latest)
                    ev["frame"] = str(fp)
                    ev["latest"] = str(latest)
                    ev["ocr"] = ocr_image(fp, a.ocr_lang)
                except Exception:  # noqa: BLE001
                    pass
                last_ocr_t = t
            emit(ev)
            if a.max_seconds > 0 and (now - t_wall) >= a.max_seconds:
                break
    except KeyboardInterrupt:
        pass
    finally:
        _kill_proc_group(vp)
        asr_stop.set()
        if asr_thread is not None:
            asr_thread.join(timeout=8)
        for sig, h in old_handlers.items():
            try:
                signal.signal(sig, h)
            except Exception:  # noqa: BLE001
                pass
        emit({"type": "end", "frames": k + 1, "elapsed": round(time.time() - t_wall, 2),
              "source_type": "live" if _is_url(src) else "file",
              "events_file": str(events_path), "ocr_engine": ocr_engine() if do_ocr else "none"})
        ev_f.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="video_eye.py",
        description="video-eye: 把视频压缩成 AI 可读的多模态材料包（关键帧宫格+时间线+语音转写+画面文字）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例:
  python3 video_eye.py /path/video.mp4
  python3 video_eye.py https://example.com/v.mp4 --mode deep --print md
  python3 video_eye.py a.mp4 b.mp4 --out /tmp/out --model small
""",
    )
    p.add_argument("inputs", nargs="+", help="视频文件路径或 URL（可多个）")
    p.add_argument("--out", default=None, help="输出目录（默认 ./video_eye_out/<视频名>）")
    p.add_argument("--mode", default="standard", choices=["fast", "standard", "deep"], help="分析档位，默认 standard")
    p.add_argument("--max-frames", type=int, default=0, help="关键帧上限（覆盖 mode 默认）")
    p.add_argument("--model", default="base", help="whisper 模型: tiny/base/small/medium (默认 base 快；small 更准)")
    p.add_argument("--lang", default="auto", help="语音语言，默认 auto")
    p.add_argument("--initial-prompt", default=None, help="whisper initial_prompt，中文可加简体提示")
    p.add_argument("--start", type=float, default=0.0, help="起始秒")
    p.add_argument("--end", type=float, default=0.0, help="结束秒（0=到结尾）")
    p.add_argument("--frame-width", type=int, default=960, help="关键帧宽度上限（默认 960）")
    p.add_argument("--no-audio", action="store_true", help="跳过语音转写")
    p.add_argument("--no-ocr", action="store_true", help="跳过画面文字提取")
    p.add_argument("--ocr-lang", default="chi_sim+eng", help="tesseract 语言，默认 chi_sim+eng（RapidOCR 自带中英）")
    p.add_argument("--ocr-engine", default="auto", choices=["auto", "rapid", "tesseract"],
                   help="画面文字引擎：auto(默认 RapidOCR 优先)/rapid(质量好)/tesseract(轻量快)")
    p.add_argument("--workers", type=int, default=min(5, os.cpu_count() or 4), help="并发度")
    p.add_argument("--keep-audio", action="store_true", help="保留抽取的 audio.wav")
    p.add_argument("--force", action="store_true", help="忽略缓存强制重算")
    p.add_argument("--timeout", type=int, default=600, help="单项操作超时秒数")
    p.add_argument("--download-dir", default=None, help="URL 下载保存目录")
    p.add_argument("--report-lang", default="zh", choices=list(REPORT_LANGS),
                   help="报告输出语言: zh 中文(默认) / en English")
    p.add_argument("--print", dest="print_mode", default="summary", choices=["summary", "md", "json", "quiet"],
                   help="stdout 输出：summary(默认)/md/json/quiet")
    p.add_argument("--version", action="version", version=f"video-eye {VERSION}")
    return p


def print_result(res: dict, mode: str) -> None:
    if mode == "quiet":
        return
    if mode == "json":
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if mode == "md":
        rp = Path(res["report"])
        print(rp.read_text(encoding="utf-8") if rp.exists() else "")
        return
    # summary
    lg = res.get("report_lang", "zh")
    cached_txt = "  (缓存)" if lg == "zh" else "  (cached)"
    out_txt = "输出目录" if lg == "zh" else "Output dir"
    warn_txt = "警告" if lg == "zh" else "Warnings"
    sheet_txt = "宫格" if lg == "zh" else "Contact sheet"
    rpt_txt = "报告" if lg == "zh" else "Report"
    print(f"[video-eye] {res['status']}  {res.get('elapsed', 0)}s"
          + (cached_txt if res.get("cached") else "")
          + f"  {out_txt}: {res['output_dir']}")
    if res.get("warnings"):
        print(f"  {warn_txt}: " + ("；" if lg == "zh" else "; ").join(res["warnings"])[:400])
    sheet = Path(res["output_dir"]) / "contact_sheet.jpg"
    if sheet.exists():
        print(f"  {sheet_txt}: {sheet}")
    print(f"  {rpt_txt}: {res['report']}")


def main(argv: list[str] | None = None) -> int:
    # stdout 被管道截断（如 | head）时按 unix 惯例静默退出，不打印 BrokenPipeError 栈
    try:
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    except (AttributeError, ValueError, OSError):
        pass
    argv_l = list(sys.argv[1:] if argv is None else argv)
    if argv_l and argv_l[0] == "look":
        return cmd_look(argv_l[1:])
    if argv_l and argv_l[0] == "watch":
        return cmd_watch(argv_l[1:])
    args = build_parser().parse_args(argv_l)
    if args.max_frames <= 0:
        args.max_frames = MODE_DEFAULTS[args.mode]["max_frames"]
    args.workers = max(1, min(int(args.workers), 16))
    args.log = print
    global _OCR_FORCE
    _OCR_FORCE = args.ocr_engine

    if not have("ffmpeg") or not have("ffprobe"):
        print("[video-eye] 错误: 未找到 ffmpeg/ffprobe，请先安装 ffmpeg", file=sys.stderr)
        return 2

    multi = len(args.inputs) > 1
    results, exit_code = [], 0
    for inp in args.inputs:
        try:
            res = process(inp, args, multi=multi)
            results.append(res)
            eff_mode = "quiet" if (multi and args.print_mode == "json") else args.print_mode
            print_result(res, eff_mode)
            if res["status"] != "ok":
                exit_code = max(exit_code, 3)
        except ProbeError as e:
            print(f"[video-eye] 输入错误: {e}", file=sys.stderr)
            results.append({"input": inp, "status": "error", "error": str(e)})
            exit_code = max(exit_code, 2)
        except Exception as e:  # noqa: BLE001
            print(f"[video-eye] 处理失败: {type(e).__name__}: {e}", file=sys.stderr)
            if os.environ.get("VIDEO_EYE_DEBUG"):
                traceback.print_exc()
            results.append({"input": inp, "status": "error", "error": f"{type(e).__name__}: {e}"})
            exit_code = max(exit_code, 1)

    if multi and args.print_mode == "json":
        print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
