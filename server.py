#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""切口 · 本地音视频裁剪工具服务端（仅使用 Python 标准库 + FFmpeg）。"""

from __future__ import annotations

import array
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
EXPORT_DIR = ROOT / "导出文件"
CACHE_DIR = ROOT / ".cache"
UPLOAD_DIR = CACHE_DIR / "uploads"
JOB_DIR = CACHE_DIR / "jobs"

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_UPLOAD_BYTES = 20 * 1024 * 1024 * 1024
MIN_KEEP_SECONDS = 0.2
THUMB_COUNT = 12
PEAK_BUCKETS = 1600
MP4_LIKE = {".mp4", ".m4v", ".mov", ".m4a", ".3gp", ".3g2"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".aiff", ".aif", ".amr", ".m4b"}
VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".flv", ".ts", ".mts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".3gp", ".ogv"}

MIME_OVERRIDES = {
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".flac": "audio/flac", ".ogg": "audio/ogg", ".opus": "audio/ogg", ".wma": "audio/x-ms-wma",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
    ".mkv": "video/x-matroska", ".avi": "video/x-msvideo", ".ts": "video/mp2t", ".mts": "video/mp2t",
    ".m2ts": "video/mp2t", ".flv": "video/x-flv", ".wmv": "video/x-ms-wmv", ".3gp": "video/3gpp",
    ".ogv": "video/ogg", ".mpg": "video/mpeg", ".mpeg": "video/mpeg",
}


def find_binary(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    exe = name + (".exe" if os.name == "nt" else "")
    candidates = [
        ROOT / "ffmpeg" / "bin" / exe,
        ROOT / "bin" / exe,
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / exe,
    ]
    winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    if winget.exists():
        try:
            candidates.extend(winget.glob(f"*FFmpeg*/**/bin/{exe}"))
        except OSError:
            pass
    for c in candidates:
        try:
            if c.exists():
                return str(c)
        except OSError:
            continue
    return None


FFMPEG = find_binary("ffmpeg")
FFPROBE = find_binary("ffprobe")

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
NAME_LOCK = threading.Lock()
RESERVED_NAMES: set[str] = set()


class UserError(Exception):
    """可以直接展示给用户的错误。"""


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def cleanup_runtime() -> None:
    for folder in (UPLOAD_DIR, JOB_DIR):
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)


def sanitize_ext(ext: str) -> str:
    ext = (ext or "").lower().strip()
    if re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        return ext
    return ""


def safe_stem(name: str) -> str:
    stem = Path(name).stem.strip() or "素材"
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem)
    stem = stem.rstrip(" .")
    if len(stem) > 70:
        stem = stem[:70].rstrip(" .")
    return stem or "素材"


def display_ext(name: str) -> str:
    ext = sanitize_ext(Path(name).suffix)
    return ext or ""


def human_size(n: int | float) -> str:
    n = float(n or 0)
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024.0
        i += 1
    if i == 0:
        return f"{int(n)} B"
    return f"{n:.1f} {units[i]}"


def run_capture(cmd: list[str], timeout: float | None = 60, cwd: str | None = None) -> tuple[int, str, str]:
    try:
        cp = subprocess.run(
            cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return 124, "", "命令执行超时"
    out = cp.stdout.decode("utf-8", errors="replace")
    err = cp.stderr.decode("utf-8", errors="replace")
    return cp.returncode, out, err


def ensure_ffmpeg() -> None:
    if not FFMPEG or not FFPROBE:
        raise UserError(
            "没有找到 FFmpeg。请先安装 FFmpeg 并把它加入系统 PATH，"
            "或者把 ffmpeg.exe、ffprobe.exe 放到本工具目录下的 ffmpeg\\bin 文件夹里。"
        )


def ffprobe_json(path: Path) -> dict:
    code, out, err = run_capture([
        FFPROBE, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ], timeout=90)
    if code != 0:
        raise UserError("这个文件无法读取，可能已损坏或不是受支持的音视频格式。")
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise UserError("读取文件信息失败，请换一个文件试试。")


def parse_rate(rate: str | None) -> float:
    if not rate:
        return 0.0
    try:
        if "/" in rate:
            a, b = rate.split("/", 1)
            bval = float(b)
            return round(float(a) / bval, 3) if bval else 0.0
        return round(float(rate), 3)
    except (ValueError, ZeroDivisionError):
        return 0.0


def stream_is_cover(stream: dict) -> bool:
    disp = stream.get("disposition") or {}
    try:
        if int(disp.get("attached_pic", 0) or 0):
            return True
    except (TypeError, ValueError):
        pass
    codec = (stream.get("codec_name") or "").lower()
    tags = {str(k).lower(): str(v).lower() for k, v in (stream.get("tags") or {}).items()}
    if codec in {"mjpeg", "png", "bmp", "gif", "webp", "tiff"}:
        try:
            dur = float(stream.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0.0
        if dur < 0.25 or "cover" in tags.get("title", "") or "cover" in tags.get("comment", ""):
            return True
    return False


def analyze_media(path: Path, original_name: str) -> dict:
    info = ffprobe_json(path)
    fmt = info.get("format") or {}
    streams = info.get("streams") or []
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    real_video = [s for s in video_streams if not stream_is_cover(s)]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    if not real_video and not audio_streams:
        raise UserError("文件里没有找到音频或视频内容。")

    media_type = "video" if real_video else "audio"

    durations = []
    for candidate in [fmt.get("duration")] + [s.get("duration") for s in streams]:
        try:
            d = float(candidate)
            if d > 0:
                durations.append(d)
        except (TypeError, ValueError):
            continue
    duration = max(durations) if durations else 0.0
    if duration <= 0:
        raise UserError("无法读取这个文件的时长，请换一个文件试试。")

    try:
        size = path.stat().st_size
    except OSError:
        size = int(fmt.get("size") or 0)

    ext = display_ext(original_name)
    if not ext:
        ext = ".mp4" if media_type == "video" else ".mp3"

    video_meta = None
    if real_video:
        v = real_video[0]
        fps = parse_rate(v.get("avg_frame_rate")) or parse_rate(v.get("r_frame_rate"))
        video_meta = {
            "codec": v.get("codec_name") or "未知",
            "width": int(v.get("width") or 0),
            "height": int(v.get("height") or 0),
            "fps": fps,
            "pix_fmt": v.get("pix_fmt") or "",
            "profile": v.get("profile") or "",
            "bitrate": int(v.get("bit_rate") or 0) if str(v.get("bit_rate") or "").isdigit() else 0,
        }

    audio_meta = None
    if audio_streams:
        a = audio_streams[0]
        audio_meta = {
            "codec": a.get("codec_name") or "未知",
            "sample_rate": int(a.get("sample_rate") or 0) if str(a.get("sample_rate") or "").isdigit() else 0,
            "channels": int(a.get("channels") or 0) if str(a.get("channels") or "").isdigit() else 0,
            "channel_layout": a.get("channel_layout") or "",
            "bitrate": int(a.get("bit_rate") or 0) if str(a.get("bit_rate") or "").isdigit() else 0,
        }

    format_names = [x for x in (fmt.get("format_name") or "").split(",") if x]
    return {
        "name": original_name,
        "ext": ext,
        "type": media_type,
        "duration": round(duration, 4),
        "size": size,
        "format": format_names[0] if format_names else (ext.lstrip(".") or "未知"),
        "format_long": fmt.get("format_long_name") or "",
        "bitrate": int(fmt.get("bit_rate") or 0) if str(fmt.get("bit_rate") or "").isdigit() else 0,
        "video": video_meta,
        "audio": audio_meta,
        "hasAudio": bool(audio_streams),
        "hasVideo": bool(real_video),
    }


def compute_peaks(src: Path, duration: float) -> list[int]:
    ensure_ffmpeg()
    rate = 4000
    buckets = PEAK_BUCKETS
    total_samples = max(1, int(round(duration * rate)))
    samples_per_bucket = max(1.0, total_samples / buckets)
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(src),
        "-vn", "-ac", "1", "-ar", str(rate), "-f", "s16le", "-",
    ]
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=creation)
    except OSError:
        return [0] * buckets

    peaks = [0] * buckets
    bucket_idx = 0
    bucket_end = int(samples_per_bucket)
    current_max = 0
    count = 0
    try:
        stdout = proc.stdout
        assert stdout is not None
        while bucket_idx < buckets:
            chunk = stdout.read(262144)
            if not chunk:
                break
            usable = len(chunk) - (len(chunk) % 2)
            if usable <= 0:
                continue
            arr = array.array("h")
            arr.frombytes(chunk[:usable])
            if sys.byteorder != "little":
                arr.byteswap()
            for val in arr:
                a = -val if val < 0 else val
                if a > current_max:
                    current_max = a
                count += 1
                if count >= bucket_end:
                    peaks[bucket_idx] = current_max
                    bucket_idx += 1
                    if bucket_idx >= buckets:
                        break
                    current_max = 0
                    bucket_end = int((bucket_idx + 1) * samples_per_bucket)
    finally:
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    if bucket_idx < buckets and current_max:
        idx = min(bucket_idx, buckets - 1)
        peaks[idx] = max(peaks[idx], current_max)

    nonzero = sorted(v for v in peaks if v > 0)
    if not nonzero:
        return [0] * buckets
    ref = nonzero[min(len(nonzero) - 1, int(len(nonzero) * 0.97))]
    ref = max(1, ref)
    out: list[int] = []
    for v in peaks:
        if v <= 0:
            out.append(0)
        else:
            val = int(round(100.0 * (min(1.0, v / ref) ** 0.65)))
            out.append(max(4, min(100, val)))
    return out


def compute_keyframes(src: Path) -> list[float]:
    """提取真正可作为切点的关键帧时间。

    优先读取视频包的 K 标记（对 H.264/H.265/VP9/AV1 都可靠）；只有拿不到时才退回逐帧探测。
    """
    ensure_ffmpeg()
    code, out, _ = run_capture([
        FFPROBE, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(src),
    ], timeout=180)
    vals = set()
    if code == 0:
        for line in out.splitlines():
            parts = line.strip().split(",")
            if len(parts) < 2 or "K" not in parts[1]:
                continue
            try:
                t = float(parts[0])
            except ValueError:
                continue
            if t >= 0:
                vals.add(round(t, 6))
    if vals:
        vals.add(0.0)
        return sorted(vals)

    # 退回方案：逐帧读取 key_frame 标记
    for field in ("best_effort_timestamp_time", "pts_time"):
        code, out, _ = run_capture([
            FFPROBE, "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
            "-show_entries", f"frame={field}", "-of", "csv=p=0", str(src),
        ], timeout=180)
        if code != 0:
            continue
        for line in out.splitlines():
            token = line.strip().split(",")[0].strip()
            try:
                t = float(token)
            except ValueError:
                continue
            if t >= 0:
                vals.add(round(t, 6))
        if vals:
            vals.add(0.0)
            return sorted(vals)
    return [0.0]


def make_thumbnails(meta_id: str, src: Path, duration: float) -> int:
    if not FFMPEG:
        return 0
    folder = UPLOAD_DIR / meta_id / "thumbs"
    folder.mkdir(parents=True, exist_ok=True)
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def one(i: int) -> bool:
        t = duration * (i + 0.5) / THUMB_COUNT
        out = folder / f"{i}.jpg"
        for attempt in range(2):
            seek = max(0.0, t - (0.6 if attempt else 0.0))
            cmd = [
                FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-ss", f"{seek:.3f}", "-i", str(src), "-frames:v", "1",
                "-vf", "scale=360:-2", "-q:v", "5", str(out),
            ]
            try:
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=25, creationflags=creation)
            except Exception:
                continue
            try:
                if out.exists() and out.stat().st_size > 500:
                    return True
            except OSError:
                pass
        return False

    ok = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        for res in pool.map(one, range(THUMB_COUNT)):
            ok += 1 if res else 0
    return ok


def upload_dir_for(media_id: str) -> Path | None:
    if not re.fullmatch(r"[a-f0-9]{12}", media_id or ""):
        return None
    d = UPLOAD_DIR / media_id
    return d if d.is_dir() else None


def load_meta(media_id: str) -> dict | None:
    d = upload_dir_for(media_id)
    if not d:
        return None
    meta_path = d / "meta.json"
    if not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    meta["_dir"] = str(d)
    meta["_src"] = str(d / meta.get("src_filename", "source" + meta.get("ext", "")))
    return meta


def public_meta(meta: dict) -> dict:
    keys = [
        "id", "name", "ext", "type", "duration", "size", "format", "format_long", "bitrate",
        "video", "audio", "hasAudio", "hasVideo", "peaks", "thumbs", "keyframes",
    ]
    return {k: meta.get(k) for k in keys}


# ---------------------------------------------------------------------------
# 裁剪逻辑
# ---------------------------------------------------------------------------

def merge_ranges(ranges: list, duration: float, min_gap: float = 0.005) -> list[tuple[float, float]]:
    cleaned: list[list[float]] = []
    for r in ranges or []:
        try:
            a = max(0.0, min(duration, float(r.get("start"))))
            b = max(0.0, min(duration, float(r.get("end"))))
        except (TypeError, ValueError, AttributeError):
            continue
        if b - a <= min_gap:
            continue
        if a > b:
            a, b = b, a
        if cleaned and a <= cleaned[-1][1] + min_gap:
            cleaned[-1][1] = max(cleaned[-1][1], b)
        else:
            cleaned.append([a, b])
    return [(round(a, 6), round(b, 6)) for a, b in cleaned]


def complement_ranges(removed: list[tuple[float, float]], duration: float, min_len: float = 0.02) -> list[tuple[float, float]]:
    kept: list[tuple[float, float]] = []
    cur = 0.0
    for a, b in removed:
        if a - cur > min_len:
            kept.append((cur, a))
        cur = max(cur, b)
    if duration - cur > min_len:
        kept.append((cur, duration))
    return kept


def snap_to_keyframes(removed: list[tuple[float, float]], duration: float, keyframes: list[float]) -> list[tuple[float, float]]:
    kfs = sorted(set([0.0] + [float(k) for k in keyframes if 0 <= float(k) <= duration + 0.01]))
    out: list[tuple[float, float]] = []
    for a, b in removed:
        if a <= 0.05:
            sa = 0.0
        else:
            prev = [k for k in kfs if k <= a + 0.02]
            sa = prev[-1] if prev else 0.0
        if b >= duration - 0.15:
            sb = duration
        else:
            nxt = [k for k in kfs if k >= b - 0.02]
            sb = nxt[0] if nxt else duration
        if sb <= sa + 0.02:
            later = [k for k in kfs if k > sa + 0.02]
            sb = later[0] if later else duration
        sa = max(0.0, min(duration, sa))
        sb = max(0.0, min(duration, sb))
        if sb - sa > 0.02:
            out.append((round(sa, 6), round(sb, 6)))
    return merge_ranges([{"start": a, "end": b} for a, b in out], duration, 0.001)


def probe_duration(path: Path) -> float:
    info = ffprobe_json(path)
    fmt = info.get("format") or {}
    candidates = [fmt.get("duration")] + [s.get("duration") for s in (info.get("streams") or [])]
    best = 0.0
    for c in candidates:
        try:
            v = float(c)
            if v > best:
                best = v
        except (TypeError, ValueError):
            continue
    return best


def update_job(job_id: str, **kwargs) -> None:
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(kwargs)


def reserve_output_path(meta: dict) -> Path:
    ext = sanitize_ext(meta.get("ext") or "")
    if not ext:
        ext = ".mp4" if meta.get("type") == "video" else ".mp3"
    stem = safe_stem(meta.get("name") or "素材")
    with NAME_LOCK:
        n = 1
        while True:
            suffix = "_已裁剪" if n == 1 else f"_已裁剪_{n}"
            candidate = EXPORT_DIR / f"{stem}{suffix}{ext}"
            key = str(candidate).lower()
            if not candidate.exists() and key not in RESERVED_NAMES:
                RESERVED_NAMES.add(key)
                return candidate
            n += 1


def release_output_path(path: Path) -> None:
    with NAME_LOCK:
        RESERVED_NAMES.discard(str(path).lower())


def run_ffmpeg_logged(cmd: list[str], log_path: Path, cwd: Path | None = None, timeout: float | None = None) -> tuple[int, str]:
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w", encoding="utf-8", errors="replace") as logf:
        try:
            cp = subprocess.run(
                cmd, cwd=str(cwd) if cwd else None, stdout=logf, stderr=subprocess.STDOUT,
                timeout=timeout, creationflags=creation,
            )
            code = cp.returncode
        except subprocess.TimeoutExpired:
            logf.write("\nPROCESS TIMEOUT\n")
            code = 124
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    return code, text


def run_ffmpeg_progress(cmd: list[str], expected_duration: float, job_id: str, log_path: Path,
                        base_pct: float, span_pct: float, message: str,
                        cwd: Path | None = None) -> tuple[int, str]:
    """运行 ffmpeg，并解析 -progress 输出更新任务进度。"""
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w", encoding="utf-8", errors="replace") as logf:
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(cwd) if cwd else None, stdout=subprocess.PIPE, stderr=logf,
                text=True, encoding="utf-8", errors="replace", bufsize=1, creationflags=creation,
            )
        except OSError as exc:
            return 127, str(exc)
        last_update = 0.0
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if line.startswith(("out_time_us=", "out_time_ms=")):
                try:
                    us = int(line.split("=", 1)[1].strip())
                except ValueError:
                    continue
                if expected_duration > 0:
                    frac = max(0.0, min(1.0, us / 1_000_000.0 / expected_duration))
                    now = time.time()
                    if now - last_update > 0.25:
                        update_job(job_id, progress=round(base_pct + span_pct * frac, 1), message=message)
                        last_update = now
            elif line == "progress=end":
                update_job(job_id, progress=round(base_pct + span_pct, 1), message=message)
        proc.wait()
        code = proc.returncode
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    return code, text


def ffmpeg_error_summary(log_text: str) -> str:
    lines = [ln.strip() for ln in (log_text or "").splitlines() if ln.strip()]
    useful = [ln for ln in lines if not ln.startswith(("ffmpeg version", "built with", "configuration:", "lib"))]
    tail = " | ".join(useful[-4:])
    if len(tail) > 260:
        tail = tail[-260:]
    return tail or "FFmpeg 没有返回详细错误"


def lossless_segment_concat(src: Path, ext: str, duration: float, removed: list[tuple[float, float]],
                            out_path: Path, tmp_dir: Path, job_id: str, is_video: bool) -> None:
    """无损裁剪：按切割点分段（-c copy），挑出保留段，再用 concat 无损拼接。"""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    points: set[float] = set()
    eps = 0.0005
    for a, b in removed:
        if eps < a < duration - eps:
            points.add(round(a, 6))
        if eps < b < duration - eps:
            points.add(round(b, 6))
    points_sorted = sorted(points)
    boundaries = [0.0] + points_sorted + [duration]
    intervals = [(boundaries[i], boundaries[i + 1]) for i in range(len(boundaries) - 1)]
    kept_flags: list[bool] = []
    for a, b in intervals:
        mid = (a + b) / 2.0
        is_removed = any(ra - 0.002 <= mid <= rb + 0.002 for ra, rb in removed)
        kept_flags.append(not is_removed)

    seg_ext = sanitize_ext(ext) or (".mp4" if is_video else ".mp3")
    for old in tmp_dir.glob("seg_*"):
        try:
            old.unlink()
        except OSError:
            pass

    update_job(job_id, progress=16, message="正在切出保留片段…")
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(src)]
    if is_video:
        cmd += ["-map", "0:v:0", "-map", "0:a?"]
    else:
        cmd += ["-map", "0:a:0"]
    cmd += ["-c", "copy", "-map_metadata", "0"]
    if points_sorted:
        cmd += [
            "-f", "segment",
            "-segment_times", ",".join(f"{p:.6f}" for p in points_sorted),
            "-reset_timestamps", "1",
        ]
    cmd += ["seg_%05d" + seg_ext]
    code, text = run_ffmpeg_logged(cmd, tmp_dir / "segment.log", cwd=tmp_dir)
    if code != 0:
        raise RuntimeError("无损分段失败: " + ffmpeg_error_summary(text))

    seg_files = sorted(p for p in tmp_dir.glob("seg_*") if re.fullmatch(r"seg_\d{5}" + re.escape(seg_ext), p.name))
    if len(seg_files) != len(kept_flags):
        raise RuntimeError(f"无损分段数量与预期不一致（{len(seg_files)} != {len(kept_flags)}）")
    keep_files = [p.name for p, keep in zip(seg_files, kept_flags) if keep]
    if not keep_files:
        raise RuntimeError("没有可拼接的保留片段")

    list_path = tmp_dir / "concat.txt"
    with open(list_path, "w", encoding="utf-8", newline="\n") as f:
        for name in keep_files:
            f.write("file '" + name.replace("'", "'\\''") + "'\n")

    update_job(job_id, progress=62, message="正在无损拼接剩余部分…")
    out_cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "concat", "-safe", "0", "-i", "concat.txt",
        "-map", "0", "-c", "copy", "-map_metadata", "0",
    ]
    if seg_ext in MP4_LIKE:
        out_cmd += ["-movflags", "+faststart"]
    out_cmd += [str(out_path)]
    code, text = run_ffmpeg_logged(out_cmd, tmp_dir / "concat.log", cwd=tmp_dir)
    if code != 0:
        raise RuntimeError("无损拼接失败: " + ffmpeg_error_summary(text))
    if not out_path.exists() or out_path.stat().st_size < 200:
        raise RuntimeError("无损拼接没有生成有效文件")


def choose_precise_video_codec(meta: dict) -> tuple[list[str], str]:
    ext = sanitize_ext(meta.get("ext") or "")
    vcodec = ((meta.get("video") or {}).get("codec") or "").lower()
    if ext == ".webm" or vcodec in {"vp8", "vp9", "av1"} and ext in {".webm", ".ogv"}:
        return ["-c:v", "libvpx-vp9", "-crf", "26", "-b:v", "0", "-deadline", "good", "-cpu-used", "4", "-row-mt", "1"], "libopus"
    if vcodec == "hevc" and ext in {".mkv", ".mov", ".mp4"}:
        return ["-c:v", "libx265", "-preset", "fast", "-crf", "21", "-tag:v", "hvc1"], "aac"
    return ["-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p"], "aac"


def choose_audio_codec(meta: dict, ext: str, for_audio_only: bool = False) -> list[str]:
    a = meta.get("audio") or {}
    codec = (a.get("codec") or "").lower()
    src_br = int(a.get("bitrate") or 0)
    kbps = 192
    if src_br > 0:
        kbps = max(128, min(320, int(round(src_br / 1000.0))))

    if ext == ".wav" or (for_audio_only and codec.startswith("pcm_")):
        if codec.startswith("pcm_"):
            return ["-c:a", codec]
        return ["-c:a", "pcm_s16le"]
    if ext == ".flac" or (for_audio_only and codec == "flac"):
        return ["-c:a", "flac", "-compression_level", "5"]
    if ext in {".ogg", ".oga"} or (for_audio_only and codec == "vorbis"):
        return ["-c:a", "libvorbis", "-q:a", "6"]
    if ext == ".opus" or (for_audio_only and codec == "opus"):
        return ["-c:a", "libopus", "-b:a", "160k"]
    if ext == ".mp3" or (for_audio_only and codec == "mp3"):
        return ["-c:a", "libmp3lame", "-b:a", f"{kbps}k"]
    if ext in {".m4a", ".aac", ".m4b", ".mp4", ".mov", ".m4v", ".3gp"} or (for_audio_only and codec == "aac"):
        return ["-c:a", "aac", "-b:a", f"{kbps}k"]
    if ext == ".wma" or (for_audio_only and codec in {"wmav2", "wmav1"}):
        return ["-c:a", "wmav2", "-b:a", f"{kbps}k"]
    if ext == ".aiff" or ext == ".aif":
        return ["-c:a", "pcm_s16be"]
    return ["-c:a", "aac", "-b:a", f"{kbps}k"]


def precise_export(meta: dict, kept: list[tuple[float, float]], out_path: Path, tmp_dir: Path,
                   job_id: str, log_path: Path) -> None:
    """重编码精确裁剪：按保留区间逐段 trim + concat。"""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    ext = sanitize_ext(meta.get("ext") or "") or (".mp4" if meta.get("type") == "video" else ".mp3")
    src = meta["_src"]
    expected = sum(b - a for a, b in kept)
    if expected <= 0:
        raise UserError("没有可保留的内容。")

    update_job(job_id, progress=10, message="正在按精确切点重新编码…")
    if meta["type"] == "video":
        has_audio = bool(meta.get("hasAudio"))
        chains: list[str] = []
        concat_inputs: list[str] = []
        for i, (a, b) in enumerate(kept):
            chains.append(f"[0:v:0]trim=start={a:.4f}:end={b:.4f},setpts=PTS-STARTPTS[v{i}]")
            concat_inputs.append(f"[v{i}]")
            if has_audio:
                chains.append(f"[0:a:0]atrim=start={a:.4f}:end={b:.4f},asetpts=PTS-STARTPTS[a{i}]")
                concat_inputs.append(f"[a{i}]")
        n = len(kept)
        if has_audio:
            chains.append("".join(concat_inputs) + f"concat=n={n}:v=1:a=1[vout][aout]")
        else:
            chains.append("".join(concat_inputs) + f"concat=n={n}:v=1:a=0[vout]")
        filter_complex = ";".join(chains)
        v_args, a_encoder = choose_precise_video_codec(meta)
        cmd = [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-progress", "pipe:1", "-nostats",
            "-i", src, "-filter_complex", filter_complex,
            "-map", "[vout]",
        ]
        if has_audio:
            audio_args = choose_audio_codec({"audio": meta.get("audio") or {}}, ext)
            if a_encoder == "libopus" or ext == ".webm" or ext == ".ogv":
                a_args = ["-c:a", "libopus", "-b:a", "160k"]
            elif audio_args and audio_args[0] == "-c:a" and audio_args[1] == "aac":
                a_args = audio_args
            else:
                a_args = audio_args
            cmd += ["-map", "[aout]"] + v_args + a_args
        else:
            cmd += v_args
        if ext in MP4_LIKE:
            cmd += ["-movflags", "+faststart"]
        cmd += ["-map_metadata", "0", str(out_path)]
    else:
        chains = [
            f"[0:a:0]atrim=start={a:.4f}:end={b:.4f},asetpts=PTS-STARTPTS[a{i}]"
            for i, (a, b) in enumerate(kept)
        ]
        chains.append("".join(f"[a{i}]" for i in range(len(kept))) + f"concat=n={len(kept)}:v=0:a=1[aout]")
        filter_complex = ";".join(chains)
        a_args = choose_audio_codec(meta, ext, for_audio_only=True)
        cmd = [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-progress", "pipe:1", "-nostats",
            "-i", src, "-filter_complex", filter_complex, "-map", "[aout]", "-vn",
        ] + a_args + ["-map_metadata", "0", str(out_path)]

    code, text = run_ffmpeg_progress(
        cmd, expected, job_id, log_path, 12, 82,
        "正在重新编码并拼接…" if meta["type"] == "video" else "正在重新编码音频…",
    )
    if code != 0:
        raise RuntimeError("精确裁剪失败: " + ffmpeg_error_summary(text))
    if not out_path.exists() or out_path.stat().st_size < 200:
        raise RuntimeError("精确裁剪没有生成有效文件")


def export_worker(job_id: str, media_id: str, requested_ranges: list, mode: str) -> None:
    t0 = time.time()
    out_path: Path | None = None
    job_tmp = JOB_DIR / job_id
    try:
        meta = load_meta(media_id)
        if not meta:
            raise UserError("找不到原始文件，请重新上传一次。")
        src = Path(meta["_src"])
        if not src.exists():
            raise UserError("原始文件已被清理，请重新上传一次。")
        duration = float(meta["duration"])
        requested = merge_ranges(requested_ranges, duration)
        if not requested:
            raise UserError("请先在时间轴上框出要裁掉的部分。")
        removed = requested
        fallback_note = ""
        lossless_adjusted = False

        update_job(job_id, status="running", progress=4, message="正在准备裁剪…")

        if meta["type"] == "video":
            if mode == "lossless":
                applied = snap_to_keyframes(requested, duration, meta.get("keyframes") or [0.0])
                kept = complement_ranges(applied, duration)
                if not kept or sum(b - a for a, b in kept) < MIN_KEEP_SECONDS:
                    raise UserError("按关键帧对齐后没有可保留的画面。请缩小选区，或改用「精准切点」模式。")
                lossless_adjusted = any(abs(x[0] - y[0]) > 0.05 or abs(x[1] - y[1]) > 0.05
                                        for x, y in zip(applied, requested)) or len(applied) != len(requested)
                removed = applied
                out_path = reserve_output_path(meta)
                try:
                    lossless_segment_concat(
                        src, meta["ext"], duration, removed, out_path, job_tmp / "lossless", job_id, is_video=True,
                    )
                    if not out_path.exists() or out_path.stat().st_size < 200:
                        raise RuntimeError("无损输出文件无效")
                except Exception as exc:
                    log(f"无损视频直拼失败，自动回退重编码：{exc}")
                    if out_path.exists():
                        try:
                            out_path.unlink()
                        except OSError:
                            pass
                    fallback_note = "当前视频封装无法无损直拼，已自动改为高质量重编码。"
                    precise_export(meta, kept, out_path, job_tmp / "precise", job_id, job_tmp / "precise.log")
            else:
                kept = complement_ranges(removed, duration)
                if not kept or sum(b - a for a, b in kept) < MIN_KEEP_SECONDS:
                    raise UserError("不能把整段视频都裁掉，至少要保留 0.2 秒。")
                out_path = reserve_output_path(meta)
                precise_export(meta, kept, out_path, job_tmp / "precise", job_id, job_tmp / "precise.log")
        else:
            kept = complement_ranges(removed, duration)
            if not kept or sum(b - a for a, b in kept) < 0.02:
                raise UserError("不能把整段音频都裁掉，至少要留一点声音。")
            out_path = reserve_output_path(meta)
            try:
                lossless_segment_concat(
                    src, meta["ext"], duration, removed, out_path, job_tmp / "lossless", job_id, is_video=False,
                )
                if not out_path.exists() or out_path.stat().st_size < 100:
                    raise RuntimeError("无损输出文件无效")
            except Exception as exc:
                log(f"无损音频直拼失败，自动回退重编码：{exc}")
                if out_path.exists():
                    try:
                        out_path.unlink()
                    except OSError:
                        pass
                fallback_note = "当前音频封装无法无损直拼，已自动改为高质量重编码。"
                precise_export(meta, kept, out_path, job_tmp / "precise", job_id, job_tmp / "precise.log")

        update_job(job_id, progress=96, message="正在检查导出文件…")
        out_dur = probe_duration(out_path)
        if out_dur <= 0:
            raise RuntimeError("导出的文件无法正常读取")
        out_size = out_path.stat().st_size
        actual_removed = max(0.0, duration - out_dur) if fallback_note else sum(b - a for a, b in removed)
        applied_list = [{"start": round(a, 3), "end": round(b, 3)} for a, b in removed]
        result = {
            "filename": out_path.name,
            "path": str(out_path),
            "download_url": f"/api/download/{job_id}",
            "size": out_size,
            "duration_before": round(duration, 3),
            "duration_after": round(out_dur, 3),
            "removed_seconds": round(actual_removed, 3),
            "removed_applied": applied_list,
            "mode_used": "precise" if (mode == "precise" or fallback_note) else "lossless",
            "fallback": bool(fallback_note),
            "keyframe_adjusted": bool(lossless_adjusted),
            "note": fallback_note,
            "elapsed": round(time.time() - t0, 2),
        }
        shutil.rmtree(job_tmp, ignore_errors=True)
        update_job(job_id, status="done", progress=100, message="导出完成", result=result)
        log(f"导出完成：{out_path.name}（{human_size(out_size)}，{out_dur:.2f}s，用时 {result['elapsed']}s）")
    except Exception as exc:
        if out_path is not None:
            try:
                if out_path.exists():
                    out_path.unlink()
            except OSError:
                pass
            release_output_path(out_path)
        message = str(exc) if isinstance(exc, UserError) else ("导出失败：" + str(exc))
        log(f"导出失败 {job_id}: {exc}")
        update_job(job_id, status="error", message="导出失败", error=message, progress=100)


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------

class AppHandler(BaseHTTPRequestHandler):
    server_version = "Qiekou/1.0"

    def log_message(self, fmt: str, *args) -> None:  # 静音默认访问日志，避免刷屏
        return

    # ---- 基础发送 ----
    def send_json(self, obj: dict, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._write(body)

    def send_error_json(self, message: str, status: int = 400) -> None:
        self.send_json({"error": message}, status=status)

    def _write(self, data: bytes) -> None:
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _origin_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        if host not in {"127.0.0.1", "localhost", "::1"}:
            return False
        origin = self.headers.get("Origin")
        if origin:
            port = self.server.server_port
            allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}", f"http://[::1]:{port}"}
            if origin.rstrip("/") not in allowed:
                return False
        return True

    # ---- GET ----
    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/media/"):
            self._handle_media(parsed.path.rsplit("/", 1)[-1], head_only=True)
        elif parsed.path.startswith("/api/download/"):
            self._handle_download(parsed.path.rsplit("/", 1)[-1], head_only=True)
        else:
            self.send_response(200)
            self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            self._serve_index()
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if path == "/api/health":
            self.send_json({
                "ok": True, "ffmpeg": bool(FFMPEG), "ffprobe": bool(FFPROBE),
                "version": "1.0", "port": self.server.server_port,
            })
            return
        if path.startswith("/api/media/"):
            self._handle_media(path.split("/api/media/", 1)[1].strip("/"))
            return
        if path.startswith("/api/thumb/"):
            parts = path.split("/api/thumb/", 1)[1].strip("/").split("/")
            if len(parts) == 2:
                self._handle_thumb(parts[0], parts[1])
            else:
                self.send_error_json("无效的缩略图请求", 404)
            return
        if path.startswith("/api/job/"):
            job_id = path.rsplit("/", 1)[-1]
            with JOBS_LOCK:
                job = dict(JOBS.get(job_id) or {})
            if not job:
                self.send_error_json("找不到导出任务", 404)
            else:
                job.pop("tmp", None)
                self.send_json(job)
            return
        if path.startswith("/api/download/"):
            self._handle_download(path.rsplit("/", 1)[-1])
            return

        # 其余静态文件（如果以后有）
        rel = path.lstrip("/")
        candidate = (WEB_DIR / rel).resolve()
        try:
            candidate.relative_to(WEB_DIR.resolve())
            if candidate.is_file():
                data = candidate.read_bytes()
                ctype = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self._write(data)
                return
        except (ValueError, OSError):
            pass
        self.send_error_json("页面不存在", 404)

    def _serve_index(self) -> None:
        index = WEB_DIR / "index.html"
        if not index.exists():
            self.send_error_json("缺少前端页面文件 web/index.html", 500)
            return
        data = index.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._write(data)

    def _handle_media(self, media_id: str, head_only: bool = False) -> None:
        meta = load_meta(media_id)
        if not meta:
            self.send_error_json("找不到这个素材，请重新上传。", 404)
            return
        file_path = Path(meta["_src"])
        if not file_path.exists():
            self.send_error_json("素材文件已被清理，请重新上传。", 404)
            return
        ext = display_ext(meta.get("name") or "") or sanitize_ext(meta.get("ext") or "")
        ctype = MIME_OVERRIDES.get(ext) or mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        try:
            size = file_path.stat().st_size
        except OSError:
            self.send_error_json("无法读取素材文件。", 500)
            return

        range_header = self.headers.get("Range")
        start, end = 0, size - 1
        partial = False
        if range_header:
            m = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
            if m:
                g1, g2 = m.group(1), m.group(2)
                if g1:
                    start = int(g1)
                    end = int(g2) if g2 else size - 1
                elif g2:
                    length = int(g2)
                    start = max(0, size - length)
                    end = size - 1
                end = min(end, size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                partial = True

        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if head_only:
            return
        try:
            with open(file_path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(262144, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _handle_thumb(self, media_id: str, idx_raw: str) -> None:
        if not re.fullmatch(r"\d{1,2}", idx_raw or ""):
            self.send_error_json("无效的缩略图编号", 404)
            return
        idx = int(idx_raw)
        if idx < 0 or idx >= THUMB_COUNT:
            self.send_error_json("无效的缩略图编号", 404)
            return
        d = upload_dir_for(media_id)
        thumb = d / "thumbs" / f"{idx}.jpg" if d else None
        if not thumb or not thumb.exists():
            self.send_error_json("缩略图不存在", 404)
            return
        data = thumb.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        self._write(data)

    def _handle_download(self, job_id: str, head_only: bool = False) -> None:
        with JOBS_LOCK:
            job = dict(JOBS.get(job_id) or {})
        result = job.get("result") if job else None
        if not result:
            self.send_error_json("找不到导出文件", 404)
            return
        file_path = Path(result.get("path") or "")
        try:
            file_path.resolve().relative_to(EXPORT_DIR.resolve())
        except (ValueError, OSError):
            self.send_error_json("非法的文件路径", 403)
            return
        if not file_path.exists():
            self.send_error_json("导出文件已不存在", 404)
            return
        size = file_path.stat().st_size
        fname = file_path.name
        ctype = MIME_OVERRIDES.get(sanitize_ext(file_path.suffix)) or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f"attachment; filename=\"download{file_path.suffix}\"; filename*=UTF-8''{quote(fname)}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if head_only:
            return
        try:
            with open(file_path, "rb") as f:
                while True:
                    chunk = f.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    # ---- POST ----
    def do_POST(self) -> None:
        if not self._origin_ok():
            self.send_error_json("只允许本机页面访问这个服务。", 403)
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/upload":
            self._handle_upload(parsed)
            return
        if path == "/api/export":
            self._handle_export()
            return
        if path in ("/api/open-folder", "/api/reveal"):
            self._handle_open_folder()
            return
        self.send_error_json("接口不存在", 404)

    def _read_json_body(self, limit: int = 2 * 1024 * 1024) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > limit:
            self.send_error_json("请求内容无效", 400)
            return None
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_error_json("请求内容不是有效的 JSON", 400)
            return None
        if not isinstance(data, dict):
            self.send_error_json("请求内容格式不正确", 400)
            return None
        return data

    def _handle_upload(self, parsed) -> None:
        ensure_ffmpeg()
        qs = parse_qs(parsed.query)
        name = unquote((qs.get("name") or [""])[0]).strip()
        if not name:
            self.send_error_json("缺少文件名", 400)
            return
        name = re.sub(r"[\x00-\x1f]", "", name)[:220]
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self.send_error_json("没有收到文件内容", 400)
            return
        if length > MAX_UPLOAD_BYTES:
            self.send_error_json("文件太大，暂不支持超过 20 GB 的文件。", 413)
            return

        media_id = uuid.uuid4().hex[:12]
        work_dir = UPLOAD_DIR / media_id
        work_dir.mkdir(parents=True, exist_ok=False)
        ext = display_ext(name) or ".bin"
        part_path = work_dir / "upload.part"
        src_path = work_dir / ("source" + sanitize_ext(ext))
        try:
            remaining = length
            with open(part_path, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            if remaining > 0:
                raise UserError("文件上传中断，请重试。")
            part_path.replace(src_path)
            log(f"收到文件：{name}（{human_size(length)}），开始分析…")
            meta = analyze_media(src_path, name)
            ext2 = meta["ext"]
            if src_path.suffix.lower() != ext2:
                new_path = work_dir / ("source" + ext2)
                src_path.replace(new_path)
                src_path = new_path
            meta.update({
                "id": media_id,
                "src_filename": src_path.name,
                "created": int(time.time()),
            })
            if meta["type"] == "video" and meta.get("video"):
                meta["keyframes"] = compute_keyframes(src_path)
                meta["thumbs"] = make_thumbnails(media_id, src_path, meta["duration"])
                meta["peaks"] = compute_peaks(src_path, meta["duration"]) if meta["hasAudio"] else []
            else:
                meta["keyframes"] = []
                meta["thumbs"] = 0
                meta["peaks"] = compute_peaks(src_path, meta["duration"])
            (work_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            log(f"分析完成：{name}，{meta['duration']:.2f}s，{meta['type']}，缩略图 {meta.get('thumbs', 0)} 张")
            self.send_json({"item": public_meta(meta)})
        except UserError as exc:
            shutil.rmtree(work_dir, ignore_errors=True)
            self.send_error_json(str(exc), 400)
        except Exception as exc:
            shutil.rmtree(work_dir, ignore_errors=True)
            log(f"上传处理失败：{exc}")
            self.send_error_json("处理文件时出错：" + str(exc), 500)

    def _handle_export(self) -> None:
        data = self._read_json_body()
        if data is None:
            return
        media_id = str(data.get("id") or "")
        meta = load_meta(media_id)
        if not meta:
            self.send_error_json("素材已失效，请重新上传一次。", 404)
            return
        ranges = data.get("ranges")
        if not isinstance(ranges, list) or not ranges:
            self.send_error_json("请先框选要裁掉的部分。", 400)
            return
        mode = str(data.get("mode") or "lossless")
        if mode not in ("lossless", "precise"):
            self.send_error_json("不支持的导出模式。", 400)
            return
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id, "status": "queued", "progress": 0, "message": "正在排队…",
            "created": time.time(),
        }
        with JOBS_LOCK:
            JOBS[job_id] = job
        t = threading.Thread(target=export_worker, args=(job_id, media_id, ranges, mode), daemon=True)
        t.start()
        self.send_json({"job_id": job_id}, status=202)

    def _handle_open_folder(self) -> None:
        # 读取可选 JSON，不强制
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 0:
                self.rfile.read(min(length, 65536))
        except Exception:
            pass
        try:
            EXPORT_DIR.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(str(EXPORT_DIR))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(EXPORT_DIR)])
            else:
                subprocess.Popen(["xdg-open", str(EXPORT_DIR)])
            self.send_json({"ok": True, "path": str(EXPORT_DIR)})
        except Exception as exc:
            self.send_error_json("无法打开导出文件夹：" + str(exc), 500)


def pick_port(preferred: int = DEFAULT_PORT) -> int:
    for port in range(preferred, preferred + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((HOST, port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((HOST, 0))
        return int(s.getsockname()[1])


def make_server() -> ThreadingHTTPServer:
    port = pick_port()
    server = ThreadingHTTPServer((HOST, port), AppHandler)
    server.daemon_threads = True
    return server


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    cleanup_runtime()
    ensure_ffmpeg()
    server = make_server()
    port = server.server_port
    url = f"http://127.0.0.1:{port}/"
    log("")
    log("  切口 · 本地音视频裁剪")
    log(f"  打开页面：{url}")
    log(f"  导出目录：{EXPORT_DIR}")
    log("  这个窗口就是程序本体，使用期间请不要关闭；关闭窗口即退出。")
    log("")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("已退出。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
