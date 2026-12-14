import asyncio
import hashlib
import json
import os
import tempfile
import wave

from src.core.config import get_settings
from src.parent import store
from src.study import audio_dictation as data


PROMPTS = {
    "waiting": "写好了吗？写好后说下一个，没听清可以说再听一遍。",
    "last": "这是最后一个词。写好后说写好了，就能完成听写。没听清可以说再听一遍。",
    "completed": "本轮听写完成啦！辛苦了，学习报告已经生成，可以在小程序里查看。",
    "ended": "本轮听写已结束，学习进度已经保存，可以在小程序里查看报告。",
}


async def prepare(device, task, kind, selected=None):
    text = PROMPTS[kind]
    selected = selected if selected is not None else store.voice_settings(task["child_id"])
    voice = selected.get("voice_id") or get_settings().doubao_tts_voice
    speech_rate = round((float(selected.get("speed", 1.0)) - 1) * 100)
    rate = device.downlink_sample_rate
    engine = device.assistant.tts_voice
    identity = [type(engine).__module__, type(engine).__qualname__, text, voice, speech_rate, rate]
    digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:24]
    target = data.folder(task["task_id"]) / f"prompt-{digest}-{rate}.wav"
    if target.exists():
        return target
    pcm = bytearray()

    def receive(chunk):
        if len(pcm) + len(chunk) > rate * 2 * 20:
            raise ValueError("听写交互提示超过时长限制")
        pcm.extend(chunk)

    if hasattr(engine, "generate_speech_async"):
        await asyncio.wait_for(engine.generate_speech_async(
            text, receive, rate, voice=voice, speech_rate=speech_rate), timeout=25)
    else:
        await asyncio.wait_for(asyncio.to_thread(engine.generate_speech, text, receive, rate), timeout=25)
    if len(pcm) < rate // 5 or len(pcm) % 2:
        raise ValueError("日常音色未能生成听写交互提示")
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, suffix=".wav")
    try:
        with os.fdopen(descriptor, "wb") as output:
            with wave.open(output, "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(rate)
                audio.writeframes(pcm)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target
