from __future__ import annotations

import asyncio
import json
import shutil
import wave

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse

from src.parent import runtime, store, dictation_voice
from src.parent.routes import BizError, current_account, ok
from src.study import audio_dictation as data

router = APIRouter(prefix="/study/dictations", tags=["audio-dictation"])
RUNNING = {}
_UPLOAD_LIMIT = asyncio.Semaphore(2)


def owned(task_id, account):
    try:
        task = data.load(task_id)
    except (ValueError, FileNotFoundError):
        raise BizError(40401, "听写任务不存在")
    if task.get("family_id") != account["family_id"]:
        raise BizError(40303, "无权访问此听写任务")
    return task


@router.post("")
async def upload(request: Request, account=Depends(current_account)):
    if _UPLOAD_LIMIT.locked():
        raise BizError(50301, "音频处理繁忙，请稍后重试")
    size_received = 0

    async def receive():
        nonlocal size_received
        message = await request.receive()
        size_received += len(message.get("body", b""))
        if size_received > data.MAX_BYTES + 65536:
            raise BizError(40001, "上传内容不能超过 20 MB")
        return message

    bounded_request = Request(request.scope, receive=receive)
    async with _UPLOAD_LIMIT:
        async with bounded_request.form(max_files=1, max_fields=4) as form:
            audio = form.get("file")
            child_id = form.get("child_id")
            child = store.get_child(child_id) if isinstance(child_id, str) else None
            if not child or child.get("family_id") != account["family_id"]:
                raise BizError(40303, "请选择本家庭的孩子")
            if not audio or not hasattr(audio, "read"):
                raise BizError(40001, "请选择音频文件")
            name = str(form.get("original_name") or audio.filename or "录音")[:128]
            extension = name.rsplit(".", 1)[-1].lower()
            if extension not in {"mp3", "m4a", "wav", "aac", "ogg", "amr", "flac"}:
                raise BizError(40001, "不支持此文件类型，请上传音频文件")
            task_id = data.secrets.token_hex(12)
            directory = data.folder(task_id)
            directory.mkdir(parents=True)
            try:
                source = directory / ("source." + extension)
                size = 0
                with source.open("wb") as target:
                    while block := await audio.read(65536):
                        size += len(block)
                        if size > data.MAX_BYTES:
                            raise ValueError("音频文件不能超过 20 MB")
                        target.write(block)
                normalized = directory / "audio.wav"
                duration = await asyncio.to_thread(data.normalize, source, normalized)
                clips = await asyncio.to_thread(data.suggest_clips, normalized)
                if not clips:
                    raise ValueError("未检测到有效声音，请检查音频或重新录音")
                if len(clips) > 100:
                    raise ValueError("音频超过 100 个候选片段，请拆成多份后上传")
                task = {
                    "task_id": task_id, "family_id": account["family_id"],
                    "child_id": child_id, "name": name, "created_at": data.now(),
                    "source_type": "recording" if form.get("source_type") == "recording" else "file",
                    "duration_ms": duration, "clips": clips,
                    "status": "needs_review", "reviewed": False, "report": None,
                }
                data.save(task)
                return ok(task)
            except ValueError as exc:
                shutil.rmtree(directory)
                raise BizError(40001, str(exc))
            except BaseException:
                shutil.rmtree(directory)
                raise


@router.get("/{task_id}")
async def detail(task_id: str, account=Depends(current_account)):
    task = owned(task_id, account)
    live = RUNNING.get(task_id)
    if live:
        live.model.persist()
        return ok(live.model.task)
    if task["status"] == "running":
        task["status"] = "interrupted"
        task["finished_at"] = data.now()
        if task.get("report"):
            task["report"].update(state="finished", evaluation="待继续",
                                  advice="服务中断，时长仅统计到最近一次保存；可创建新一轮听写。")
        data.save(task)
    return ok(task)


@router.get("/{task_id}/audio")
async def preview(task_id: str, account=Depends(current_account)):
    owned(task_id, account)
    return FileResponse(data.folder(task_id) / "audio.wav", media_type="audio/wav")


@router.put("/{task_id}/clips")
async def review(task_id: str, body: dict, account=Depends(current_account)):
    task = owned(task_id, account)
    if task["status"] not in {"needs_review", "ready"}:
        raise BizError(40901, "本轮已开始，不能修改分段")
    try:
        task["clips"] = data.validate_clips(body.get("clips"), task["duration_ms"])
    except ValueError as exc:
        raise BizError(40001, str(exc))
    task.update(reviewed=True, status="ready")
    data.save(task)
    return ok(task)


@router.post("/{task_id}/start")
async def start(task_id: str, body: dict, account=Depends(current_account)):
    task = owned(task_id, account)
    if task["status"] != "ready" or not task.get("reviewed"):
        raise BizError(40901, "请先试听并确认每段只有一个词；每个任务只能开始一次")
    code = store.normalize_device_code(body.get("device_code") if isinstance(body.get("device_code"), str) else "")
    binding = store.binding_of_device(code)
    if not binding or binding.get("family_id") != account["family_id"]:
        raise BizError(40303, "请选择本家庭绑定的设备")
    device = runtime.find_session(code)
    if device is None or not device.connected:
        raise BizError(50301, "设备离线，请先唤醒桌宠")
    if not getattr(device, "dictation_supported", False):
        raise BizError(40901, "设备固件尚未支持音频听写，请更新固件并重新唤醒")
    if (getattr(device, "dictation", None) or device.study_session is not None
            or device.is_processing or device.music_task is not None or device.speak_task is not None
            or not device.audio_queue.empty() or data.time.time() < device.tts_guard_until):
        raise BizError(40901, "设备正在使用，请结束当前任务后重试")
    task["device_code"] = code
    device.buffer = bytearray()
    device.silent_duration = 0
    device.last_partial_text = ""
    device.reset_asr()
    controller = Controller(device, data.Session(task))
    controller.model.persist()
    device.dictation = controller
    RUNNING[task_id] = controller
    device.is_awake = True
    device.ui_scene = "dictation"
    controller.play()
    return ok(controller.model.task)


@router.post("/{task_id}/end")
async def end(task_id: str, account=Depends(current_account)):
    task = owned(task_id, account)
    controller = RUNNING.get(task_id)
    if controller:
        await controller.control("end")
        task = controller.model.task
    return ok(task)


class Controller:
    def __init__(self, device, model):
        self.device = device
        self.model = model
        self.producer = None
        self.watchdog = None
        self.prompt_tasks = {}
        self.warmup = None
        self.closing = None
        self.closing_id = None
        self.closing_ack = asyncio.Event()
        self.cleaned = False
        self.control_at = None

    async def send(self, payload):
        await self.device.websocket.send(json.dumps(payload, ensure_ascii=False))

    async def state(self):
        await self.send({"type": "dictation.state", "session_id": self.model.task["session_id"],
                         "state": self.model.state, "index": self.model.index + 1,
                         "total": len(self.model.task["clips"]), "report": self.model.task.get("report")})

    def play(self):
        self.producer = asyncio.create_task(self.stream())

    async def prompt(self, kind):
        selected = store.voice_settings(self.model.task["child_id"])
        key = (kind, selected.get("voice_id"), selected.get("speed", 1.0))
        pending = self.prompt_tasks.get(key)
        if pending is None or pending.cancelled() or (pending.done() and pending.exception()):
            pending = asyncio.create_task(dictation_voice.prepare(
                self.device, self.model.task, kind, selected))
            self.prompt_tasks[key] = pending
        return await asyncio.shield(pending)

    async def warm_prompts(self, current):
        try:
            for kind in ["last", "completed", "ended"]:
                if kind != current:
                    await self.prompt(kind)
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    async def queue_pcm(self, pcm):
        for frame in self.device.opus_encoder.feed(pcm):
            while self.device.audio_queue.qsize() >= 8:
                await asyncio.sleep(0.02)
            await self.device.audio_queue.put(frame)
        await asyncio.sleep(0)

    async def stream_wave(self, path, start_ms=0, end_ms=None):
        with wave.open(str(path), "rb") as audio:
            rate = audio.getframerate()
            audio.setpos(start_ms * rate // 1000)
            remaining = ((end_ms - start_ms) * rate // 1000
                         if end_ms is not None else audio.getnframes())
            while remaining:
                count = min(960, remaining)
                await self.queue_pcm(audio.readframes(count))
                remaining -= count

    async def stream(self):
        try:
            rate = self.device.downlink_sample_rate
            directory = data.folder(self.model.task["task_id"])
            path = directory / "audio.wav"
            if rate != 16000:
                path = directory / f"audio-{rate}.wav"
                if not path.exists():
                    await asyncio.to_thread(data.normalize, directory / "audio.wav", path, rate)
            kind = "last" if self.model.index == len(self.model.task["clips"]) - 1 else "waiting"
            prompt = await self.prompt(kind)
            if self.warmup is None:
                self.warmup = asyncio.create_task(self.warm_prompts(kind))
            clip = self.model.task["clips"][self.model.index]
            with wave.open(str(prompt), "rb") as audio:
                prompt_seconds = audio.getnframes() / audio.getframerate()
            await self.send({"type": "dictation.play", "session_id": self.model.task["session_id"],
                             "playback_id": self.model.playback_id, "index": self.model.index + 1,
                             "total": len(self.model.task["clips"])})
            playback_seconds = (clip["end_ms"] - clip["start_ms"]) / 1000 + 0.35 + prompt_seconds
            self.device.tts_guard_until = data.time.time() + playback_seconds + 5
            self.device.opus_encoder.reset()
            await self.device.audio_queue.put(json.dumps({"type": "tts", "state": "start"}))
            if self.control_at is not None:
                delay = round((data.time.monotonic() - self.control_at) * 1000)
                print(f"DICTATION_STREAM task={self.model.task['task_id']} index={self.model.index + 1} preparation_ms={delay}")
            await self.stream_wave(path, clip["start_ms"], clip["end_ms"])
            remaining = rate * 350 // 1000
            while remaining:
                count = min(960, remaining)
                await self.queue_pcm(bytes(count * 2))
                remaining -= count
            await self.stream_wave(prompt)
            for frame in self.device.opus_encoder.flush():
                await self.device.audio_queue.put(frame)
            await self.device.audio_queue.put(json.dumps({"type": "tts", "state": "stop"}))
            self.watchdog = asyncio.create_task(self.await_ack())
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.finish("playback_error")

    async def await_ack(self):
        await asyncio.sleep(45)
        if self.model.state == "playing":
            await self.control("pause")

    async def played(self, payload):
        if payload.get("session_id") != self.model.task["session_id"]:
            return
        if self.closing_id and payload.get("playback_id") == self.closing_id:
            self.closing_ack.set()
            return
        if self.model.played(payload.get("playback_id")):
            if self.watchdog:
                self.watchdog.cancel()
            self.device.tts_guard_until = data.time.time() + 0.3
            self.model.persist()
            await self.state()

    async def text(self, text):
        action = data.command(text)
        if action:
            await self.control(action)

    async def control(self, action):
        if self.model.state == "finished" and self.closing is not None:
            if action in {"end", "pause"}:
                await self.finish("closing_interrupted")
            return
        result = self.model.act(action)
        if result == "ignored":
            return
        self.control_at = data.time.monotonic()
        if result == "finished":
            await self.finish(self.model.task["status"])
            return
        if self.producer and not self.producer.done():
            self.producer.cancel()
        if self.watchdog and self.watchdog is not asyncio.current_task():
            self.watchdog.cancel()
        self.device.clear_queue()
        self.device.tts_guard_until = 0
        self.model.persist()
        await self.state()
        if result == "play":
            self.play()
        else:
            await self.send({"type": "tts", "state": "stop", "interrupted": True})

    async def finish(self, reason):
        if self.cleaned:
            return
        if self.closing is not None:
            if reason not in {"completed", "ended"}:
                self.closing.cancel()
                await asyncio.gather(self.closing, return_exceptions=True)
                await self.cleanup()
            return
        self.model.finish(reason)
        if self.producer and self.producer is not asyncio.current_task():
            self.producer.cancel()
        if self.watchdog and self.watchdog is not asyncio.current_task():
            self.watchdog.cancel()
        self.device.clear_queue()
        self.device.tts_guard_until = 0
        if self.device.connected and reason in {"completed", "ended"}:
            self.closing = asyncio.create_task(self.speak_closing(reason))
        else:
            await self.cleanup()

    async def speak_closing(self, reason):
        try:
            prompt = await self.prompt(reason)
            with wave.open(str(prompt), "rb") as audio:
                seconds = audio.getnframes() / audio.getframerate()
            self.closing_id = data.secrets.token_hex(12)
            await self.send({"type": "dictation.play", "session_id": self.model.task["session_id"],
                             "playback_id": self.closing_id, "index": self.model.index + 1,
                             "total": len(self.model.task["clips"])})
            self.device.tts_guard_until = data.time.time() + seconds + 5
            self.device.opus_encoder.reset()
            await self.device.audio_queue.put(json.dumps({"type": "tts", "state": "start"}))
            await self.stream_wave(prompt)
            for frame in self.device.opus_encoder.flush():
                await self.device.audio_queue.put(frame)
            await self.device.audio_queue.put(json.dumps({"type": "tts", "state": "stop"}))
            await asyncio.wait_for(self.closing_ack.wait(), timeout=seconds + 5)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            print(f"DICTATION_CLOSING task={self.model.task['task_id']} error={type(error).__name__}")
        finally:
            await self.cleanup()

    async def cleanup(self):
        if self.cleaned:
            return
        self.cleaned = True
        pending = [task for task in [self.warmup, *self.prompt_tasks.values()]
                   if task is not None and not task.done() and task is not asyncio.current_task()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self.device.clear_queue()
        self.device.tts_guard_until = 0
        RUNNING.pop(self.model.task["task_id"], None)
        if self.device.dictation is self:
            self.device.dictation = None
        self.device.is_awake = False
        self.device.buffer = bytearray()
        self.device.silent_duration = 0
        self.device.last_partial_text = ""
        self.device.reset_asr()
        self.device.ui_scene = "idle"
        if self.device.connected:
            await self.send({"type": "tts", "state": "stop", "interrupted": True})
            await self.state()
