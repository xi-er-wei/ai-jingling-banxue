from __future__ import annotations

import json
import math
import os
import re
import secrets
import subprocess
import threading
import time
import wave
from array import array
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "data" / "audio_dictation"
MAX_BYTES = 20 * 1024 * 1024
MAX_SECONDS = 600
_LOCK = threading.RLock()
_ID = re.compile(r"^[a-f0-9]{24}$")


def now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def folder(task_id):
    if not isinstance(task_id, str) or not _ID.fullmatch(task_id):
        raise ValueError("听写任务不存在")
    return ROOT / task_id


def save(task):
    with _LOCK:
        path = folder(task["task_id"]) / "task.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)


def load(task_id):
    with _LOCK:
        return json.loads((folder(task_id) / "task.json").read_text(encoding="utf-8"))


def normalize(source, target, sample_rate=16000):
    try:
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
             "-format_whitelist", "wav,mp3,mov,m4a,mp4,aac,ogg,amr,flac",
             "-i", str(source), "-vn", "-t", str(MAX_SECONDS + 1), "-ac", "1",
             "-ar", str(sample_rate), "-c:a", "pcm_s16le", "-y", str(target)],
            capture_output=True, timeout=45,
        )
    except FileNotFoundError as exc:
        raise ValueError("服务器尚未安装 ffmpeg，请联系维护人员") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("音频处理超时，请缩短录音后重试") from exc
    if result.returncode:
        raise ValueError("音频无法解码，请使用 MP3、M4A、WAV、AAC、OGG 或 AMR 文件")
    with wave.open(str(target), "rb") as audio:
        duration = round(audio.getnframes() * 1000 / audio.getframerate())
    if not 100 <= duration <= MAX_SECONDS * 1000:
        raise ValueError("录音长度须在 0.1 秒到 10 分钟之间")
    return duration


def suggest_clips(path):
    with wave.open(str(path), "rb") as audio:
        samples = array("h", audio.readframes(audio.getnframes()))
    rms = [math.sqrt(sum(x * x for x in samples[i:i + 320]) / len(samples[i:i + 320]))
           for i in range(0, len(samples), 320)]
    threshold = max(80, max(rms, default=0) * 0.035)
    clips, start, last = [], None, 0
    for index, energy in enumerate(rms):
        if energy >= threshold:
            if start is None:
                start = max(0, index * 20 - 80)
            last = min(len(samples) // 16, (index + 1) * 20 + 120)
        elif start is not None and index * 20 - last >= 450:
            clips.append({"start_ms": start, "end_ms": last})
            start = None
    if start is not None:
        clips.append({"start_ms": start, "end_ms": last})
    return clips


def validate_clips(clips, duration):
    if not isinstance(clips, list) or not 1 <= len(clips) <= 100:
        raise ValueError("请设置 1 到 100 个单词片段")
    result, previous = [], 0
    for clip in clips:
        if not isinstance(clip, dict):
            raise ValueError("音频分段格式错误")
        start, end = clip.get("start_ms"), clip.get("end_ms")
        if (type(start) is not int or type(end) is not int or start < previous
                or end > duration or not 100 <= end - start <= 30000):
            raise ValueError("每段须为 0.1 到 30 秒，按时间排列且不能重叠")
        result.append({"start_ms": start, "end_ms": end})
        previous = end
    return result


def command(text):
    text = re.sub(r"[\s，。！？、,.!?]", "", str(text or "")).lower()
    if text in {"结束听写", "结束", "不写了", "不听了", "退出", "就到这里", "stop"}:
        return "end"
    if text in {"暂停", "停一下", "暂停听写", "等一下", "还没写好", "还没写完", "不要继续", "别继续"}:
        return "pause"
    if text in {"再听一遍", "再说一遍", "重复", "没听清", "听不清", "repeat"}:
        return "repeat"
    if text in {"下一个", "下一题", "写好了", "写完了", "继续", "next"}:
        return "next"
    return None


class Session:
    def __init__(self, task, clock=time.monotonic):
        self.task = task
        self.clock = clock
        self.started = clock()
        self.ended = None
        self.pause_started = None
        self.paused = 0.0
        self.index = 0
        self.confirmed = 0
        self.heard = set()
        self.repeats = 0
        self.state = "playing"
        self.playback_id = secrets.token_hex(12)
        self.task.update(session_id=secrets.token_hex(12), started_at=now(), status="running")

    def played(self, playback_id):
        if self.state != "playing" or playback_id != self.playback_id:
            return False
        self.heard.add(self.index)
        self.state = "waiting"
        return True

    def act(self, action):
        if self.state == "finished":
            return "ignored"
        if action == "end":
            self.finish("ended")
            return "finished"
        if action == "pause":
            if self.state != "paused":
                self.pause_started = self.clock()
                self.state = "paused"
            return "paused"
        if action == "repeat" and self.state == "waiting":
            self.repeats += 1
        elif action == "next" and self.state == "waiting":
            self.confirmed += 1
            if self.confirmed == len(self.task["clips"]):
                self.finish("completed")
                return "finished"
            self.index += 1
        elif action in {"next", "repeat"} and self.state == "paused":
            self.paused += self.clock() - self.pause_started
            self.pause_started = None
        else:
            return "ignored"
        self.state = "playing"
        self.playback_id = secrets.token_hex(12)
        return "play"

    def snapshot(self):
        current = self.ended if self.ended is not None else self.clock()
        elapsed = max(0, current - self.started)
        paused = self.paused + (self.clock() - self.pause_started if self.pause_started is not None else 0)
        total = len(self.task["clips"])
        ratio = self.confirmed / total
        label = "非常好" if self.confirmed == total else "需加强" if ratio >= 0.6 else "待努力"
        interrupted = self.task.get("status") in {"disconnected", "playback_error", "device_busy"}
        return {
            "session_id": self.task["session_id"], "state": self.state,
            "planned_total": total, "played_count": len(self.heard),
            "confirmed_count": self.confirmed, "repeat_count": self.repeats,
            "elapsed_seconds": round(elapsed, 1), "pause_seconds": round(paused, 1),
            "duration_seconds": round(max(0, elapsed - paused), 1),
            "completion_rate": round(ratio, 4), "correct_rate": None,
            "grading_status": "ungraded", "evaluation_basis": "completion",
            "evaluation": ("待继续" if interrupted else label) if self.state == "finished" else "进行中",
            "advice": "本次评价仅反映完成情况；书写结果尚未批改。",
        }

    def persist(self):
        self.task["report"] = self.snapshot()
        save(self.task)

    def finish(self, reason):
        if self.state == "finished":
            return
        if self.pause_started is not None:
            self.paused += self.clock() - self.pause_started
            self.pause_started = None
        self.state = "finished"
        self.ended = self.clock()
        self.task.update(status=reason, finished_at=now())
        self.persist()
