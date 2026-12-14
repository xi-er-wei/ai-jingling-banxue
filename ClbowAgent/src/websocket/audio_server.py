#!/usr/bin/env python3
import time
import asyncio
import threading
import websockets
import json
import struct
import wave
import builtins
import uuid
import re
from datetime import datetime

_original_print = builtins.print
def tprint(*args, **kwargs):
    now = datetime.now().strftime("%H:%M:%S")
    if args and isinstance(args[0], str):
        text = args[0]
        newlines = ""
        while text.startswith("\n"):
            newlines += "\n"
            text = text[1:]
        args = (text,) + args[1:]
        if newlines:
            _original_print(newlines, end="")
    if "end" in kwargs and kwargs["end"] == "":
        if args and isinstance(args[0], str) and args[0].startswith("\r"):
            text = args[0][1:]
            _original_print(f"\r[{now}] ", end="")
            _original_print(text, **kwargs)
            return
    else:
        _original_print(f"[{now}] ", end="")
    _original_print(*args, **kwargs)
builtins.print = tprint

from src.websocket.asr_engine import VoiceAssistant
from src.websocket.control_protocol import XiaozhiProtocol, Emotion
from src.websocket.opus_codec import OpusDecoder, OpusStreamEncoder
from src.core.config import get_settings
from src.core.security import AuthFailBanList, is_valid_mac, token_equals
from src.parent import device_identity
from src.agents import create_chat_agent
from src.study import engine, judge, store, word_card
from src.study import story as story_script
from src.study import story_session

import logging
logging.getLogger("websockets.server").setLevel(logging.WARNING)


class _HandshakeLogFilter(logging.Filter):
    """把 websockets 的握手失败日志压成一行，并附上来访 IP / 端口。

    公网端口会被扫描器随机敲门（只连 TCP 不发数据、或发不带 Upgrade 头的普通 HTTP），
    websockets 库会抛整段 traceback。这里只保留"谁在敲门 + 为什么被拒"，便于排查。
    """

    def filter(self, record):
        if record.getMessage() != "opening handshake failed":
            return True
        peer = "unknown"
        ws = getattr(record, "websocket", None)
        addr = getattr(ws, "remote_address", None) if ws is not None else None
        if isinstance(addr, tuple) and len(addr) >= 2:
            peer = f"{addr[0]}:{addr[1]}"
        elif addr:
            peer = str(addr)
        exc = record.exc_info[1] if record.exc_info else None
        reason = type(exc).__name__ if exc is not None else "unknown"
        record.msg = f"握手失败，已拒绝连接 来源={peer} 原因={reason}"
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        return True


logging.getLogger("websockets.server").addFilter(_HandshakeLogFilter())

CHANNELS = 1

# 听写报词时是否把单词的拼写/音标/词根/释义整卡上屏。
# False = 只显示"第 N / 共 M"进度（符合 prompts.py"听写中不显示拼写，防作弊"的要求），
# 讲解提问（"apple 什么意思"）时仍会显示完整卡片。
# 演示如果更希望"边报边看单词"，把这里改成 True 重新部署即可。
DICTATION_SHOW_WORD = False

# ---------- 待机页（默认形态）数据 ----------
IDLE_CITY = "沈阳"                 # 天气固定城市（后续可改成小程序配置）
IDLE_ALARM = "07:00"               # 最近闹钟：本期只做示例展示，真闹钟后续再做
IDLE_QUOTES = (
    "今天也要加油哦，慢慢来，比较快。",
    "每一个单词，都是一块小小的砖。",
    "读三遍，不如写一遍。",
    "别怕出错，错了才知道哪里不会。",
    "坚持二十分钟，胜过明天两小时。",
    "先完成，再完美。",
    "你今天多学的十分钟，明天会谢谢你。",
    "大声读出来，记得更牢。",
)
_WEATHER_CACHE = {"at": 0.0, "text": ""}
_WEATHER_TTL = 30 * 60              # 天气缓存 30 分钟

# wttr.in 的 j1 接口在部分线路下不返回 lang_zh，weatherDesc 仍是英文，
# 这里做一层常见天气的英译中兜底（设备上显示中文才自然）。
_WEATHER_ZH = {
    "sunny": "晴", "clear": "晴", "partly cloudy": "多云", "cloudy": "多云",
    "overcast": "阴", "mist": "薄雾", "fog": "雾", "haze": "霾",
    "light rain": "小雨", "light drizzle": "毛毛雨", "drizzle": "毛毛雨",
    "moderate rain": "中雨", "heavy rain": "大雨", "rain": "雨",
    "light snow": "小雪", "moderate snow": "中雪", "heavy snow": "大雪", "snow": "雪",
    "sleet": "雨夹雪", "thunderstorm": "雷阵雨", "patchy rain possible": "零星小雨",
    "patchy snow possible": "零星小雪", "blizzard": "暴风雪", "freezing fog": "冻雾",
    "light freezing rain": "冻雨", "windy": "大风",
}


def _weather_desc_zh(cur):
    """取当前天气的中文描述。

    wttr.in 的 lang_zh 字段有时仍回英文（实测"Clear"），所以三个来源依次试：
    lang_zh → weatherDesc，先查英译中表，再退回本身已是中文的那个。
    """
    candidates = []
    lang_zh = cur.get("lang_zh")
    if isinstance(lang_zh, list) and lang_zh and lang_zh[0].get("value"):
        candidates.append(lang_zh[0]["value"].strip())
    candidates.append(cur["weatherDesc"][0]["value"].strip())

    for desc in candidates:
        zh = _WEATHER_ZH.get(desc.lower())
        if zh:
            return zh
    for desc in candidates:
        if desc and not desc.isascii():
            return desc
    return candidates[-1]


def _fetch_weather(city):
    """用 wttr.in 取天气，返回如 "晴 3℃"（不含城市）；失败返回空串（待机页显示占位）。

    城市名由 msg 里的 city 字段单独下发，固件负责拼成 "沈阳 晴 3℃"，
    这里再带城市会导致屏幕上出现两个"沈阳"。
    """
    now = time.time()
    if _WEATHER_CACHE["text"] and now - _WEATHER_CACHE["at"] < _WEATHER_TTL:
        return _WEATHER_CACHE["text"]
    # 城市名走 URL 编码，避免中文直接出现在 URL 里被中间层拒掉
    import urllib.parse
    city_q = urllib.parse.quote(city)
    try:
        import requests
        resp = requests.get(
            f"https://wttr.in/{city_q}?format=j1&lang=zh",
            timeout=8,
            headers={"User-Agent": "curl/8.0"},
        )
        data = resp.json()
        cur = data["current_condition"][0]
        text = f"{_weather_desc_zh(cur)} {cur['temp_C']}℃"
        _WEATHER_CACHE.update({"at": now, "text": text})
        return text
    except Exception as e:
        print(f"[天气获取失败] {e}")
        return _WEATHER_CACHE.get("text", "")


WIDTH = 2
MAX_BYTES = 3840000

WAKE_PATTERN = r'(?:[你您].?好.?)?[少绍哨烧韶稍邵扫骚小晓笑萧授手首收守赵找朝招召].?[羽宇雨语鱼预玉誉欲娱愚域遇郁与余愉予禹御育女绿律旅虑]'


class DeviceSession:
    """每设备连接的独立会话状态"""

    def __init__(self, websocket, device_id, client_id, protocol_version,
                 assistant, uplink_sr, uplink_frame_ms, downlink_sr, downlink_frame_ms):
        self.websocket = websocket
        self.device_id = device_id
        self.client_id = client_id
        self.device_authenticated = False
        self.connection_id = uuid.uuid4().hex
        self.pairing_until = 0.0
        self.protocol_version = protocol_version
        self.assistant = assistant

        self.uplink_sample_rate = uplink_sr
        self.uplink_frame_size = uplink_sr * uplink_frame_ms // 1000
        self.downlink_sample_rate = downlink_sr
        self.downlink_frame_ms = downlink_frame_ms

        self.opus_decoder = OpusDecoder(uplink_sr, CHANNELS)
        self.opus_encoder = OpusStreamEncoder(downlink_sr, CHANNELS, downlink_frame_ms)

        self.chat_agent = create_chat_agent()
        self.asr_stream = None
        self.cloud_asr_client = None
        self.buffer = bytearray()
        self.audio_queue = asyncio.Queue()
        self.is_awake = False
        self.is_processing = False
        self.silent_duration = 0.0
        self.last_interaction_time = time.time()
        self.last_partial_text = ""
        self.connected = True
        # 打断续接截止时间：用户在 AI 播报中喊唤醒词打断后，紧接着的 listen start
        # 不应重建 ASR，否则打断瞬间说的话会被整段丢弃。见 abort / listen start 分支。
        self.asr_keep_until = 0.0
        # ---- 音乐播放状态（暂停-续播 ducking）----
        # 歌不是"打断即停"，而是暂停后等这一轮回答完自动续播；只有明确说"停下"才真停。
        self.music_task = None            # 当前音乐播放任务；None 表示当前没有音乐
        self.music_file = None            # 当前音乐文件路径
        self.music_pos = 0                # 已推送字节偏移，暂停后从这里续播
        self.music_paused = True          # True = 暂停中（暂停态不占用下行带宽）
        self.music_resume_pending = False  # 被打断过，回答完后需要续播
        self.music_paused_since = 0.0     # 本次暂停的起始时刻（用于识别"误唤醒"）
        self.music_pause_voice_seen = False  # 暂停后是否听到人声（听到=真打断，没听到=误唤醒）
        self.tts_guard_until = 0.0        # 短回复播放期间屏蔽上行音频的截止时刻（无 AEC，防回灌自指令）
        self.device_volume = 70           # 设备当前音量（0-100），用于"大一点/小一点"相对调节
        # ---- 屏幕场景（type=ui）----
        self.ui_scene = "chat"            # 当前屏幕场景：idle / chat / word / music
        self.word_card_hold = False       # 本轮是否要把单词卡留在屏上（讲解场景用，不随字幕回退）
        self.dictation_total = 0          # 本轮听写总词数（由"一共 N 个单词"解析而来）
        self.media_kind = "song"          # 当前媒体类型：song（听歌）/ story（听故事）
        self.idle_since = 0.0             # 最近一次回到待机页的时刻（防重复下发）
        # ---- 小老师学习会话（study.*）----
        # 一期不做登录：设备统一用 speaker 串设备/家长端/云端的数据，默认 child_01
        self.speaker = "child_01"
        self.dictation = None
        self.dictation_supported = False
        self.study_session = None         # 当前学习会话（故事阶段=StorySession，考词阶段=StudySession）
        self.study_task = None            # 当前的超时/推进任务（同一时刻只允许一个）
        # 一次 study.start 分两阶段：先故事学新词，再小老师考「新词 + 到期复习词」
        self.story_mode = False           # True = 正在故事阶段
        self.study_plan = {}              # 本轮计划快照（build_daily_words 的 plan）
        self.study_words = []             # 本轮全部词（复习 + 新词）
        self.study_new_words = []         # 只属于新词，讲故事用
        self.study_review_words = []      # 到期复习词，只进小老师
        self.study_pool = []              # 干扰项池（小老师 1–2 年级三选一用）
        self.speak_task = None            # 设备主动请求的故事朗读（可被 abort 取消）
        self.speak_generation = 0         # 阻止取消后的工作线程继续投递音频
        # 学习播报的串行化：同一时刻只允许一路 TTS 往编码器喂数据。
        # 没有这把锁时，"讲到一半孩子说退出"会让正在播的台词和收尾话术
        # 同时 feed 同一个 opus 编码器 → 两股声音混在一起变成杂音。
        self.study_speak_lock = asyncio.Lock()
        self.study_speak_epoch = 0        # 递增即让在途的旧播报线程立即哑掉

    def clear_queue(self):
        while not self.audio_queue.empty():
            try:
                self.audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def reset_asr(self):
        if self.assistant.is_cloud_asr:
            if self.cloud_asr_client:
                old = self.cloud_asr_client
                self.cloud_asr_client = None
                asyncio.create_task(old.stop())
        else:
            self.asr_stream = self.assistant.create_asr_stream()

    async def prewarm_cloud_asr(self):
        """提前建立豆包 ASR 的 WS 连接。

        reset_asr() 之后客户端为 None，若等第一包音频到来才创建并 start()，
        握手完成前的音频会被 "if is_running: feed_audio" 整段丢弃，
        表现为"上一轮刚答完，紧接着说话经常识别不到/只识别到后半句"。
        在设备上报开始监听时就预热，让握手与用户开口并行。
        """
        if not self.assistant.is_cloud_asr or self.cloud_asr_client is not None:
            return
        from src.websocket.asr_doubao import DoubaoASRClient
        http_session = await self.assistant.get_http_session()
        self.cloud_asr_client = DoubaoASRClient(
            self.assistant.settings.doubao_asr_appid,
            self.assistant.settings.doubao_asr_token,
            self.assistant.settings.doubao_asr_cluster,
            self.assistant.settings.doubao_asr_url,
            session=http_session,
            language=getattr(self.assistant.settings, 'doubao_asr_language', ''),
            api_key=self.assistant.settings.effective_asr_api_key,
            hotwords=self.study_hotwords(),
        )
        asyncio.create_task(self.cloud_asr_client.start())

    def study_hotwords(self):
        """只在中→英学习中给出本轮词表，普通聊天不偏向教材答案。"""
        study = self.study_session
        if study is None or not study.active or study.grade < 3:
            return []
        return [w.get("en", "") for w in study.words]


class AudioServer:
    """WebSocket 音频服务器（对接 xiaozhi-esp32 端侧协议）"""

    def __init__(self):
        print("正在初始化 AI 助手...")
        self.assistant = VoiceAssistant()
        self.sessions = {}
        settings = get_settings()
        self.ban_list = AuthFailBanList(
            max_fails=settings.ws_auth_max_fails,
            ban_seconds=float(settings.ws_auth_ban_seconds),
        )
        self.active_conns = 0

    async def _guarded(self, websocket):
        """连接数上限守卫：超过全局上限直接拒绝，并保证计数在异常路径也能回落。"""
        settings = get_settings()
        if self.active_conns >= settings.ws_max_connections:
            addr = websocket.remote_address
            print(f"[防护] 全局连接数已满 ({self.active_conns})，拒绝 {addr[0] if addr else 'unknown'}")
            await websocket.close(1013, "server busy")
            return
        self.active_conns += 1
        try:
            await self.handle_client(websocket)
        finally:
            self.active_conns -= 1

    async def handle_client(self, websocket):
        addr = websocket.remote_address
        ip = addr[0] if addr else "unknown"

        headers = websocket.request.headers
        device_id = headers.get("Device-Id", "unknown")
        client_id = headers.get("Client-Id", "unknown")
        protocol_version = headers.get("Protocol-Version", "1")
        auth = headers.get("Authorization", "")

        settings = get_settings()

        # [防护1] 认证失败封禁名单：封禁期内直接拒绝
        if self.ban_list.is_banned(ip):
            print(f"[防护] 封禁中的 IP {ip} 连接被拒 (Device-Id={device_id})")
            await websocket.close(1008, "banned")
            return

        # [防护2] token 鉴权：未配置 token 时跳过（本地调试）
        identity = device_identity.credential(device_id)
        authenticated = False
        if identity:
            token = auth.removeprefix("Bearer ")
            tls = websocket.transport.get_extra_info("ssl_object") is not None
            authenticated = (device_identity.secure_transport(
                tls, ip, headers.get("X-Forwarded-Proto", ""), settings.device_allow_insecure_transport)
                and device_identity.authenticate(device_id, client_id, token))
            if not authenticated:
                await websocket.close(1008, "device authentication failed")
                return
        elif settings.ws_auth_token:
            provided = auth[len("Bearer "):] if auth.startswith("Bearer ") else auth
            if not token_equals(provided, settings.ws_auth_token):
                banned = self.ban_list.record_fail(ip)
                print(f"[防护] {ip} Device-Id={device_id} 认证失败，断开 (触发封禁={banned})")
                await websocket.close(1008, "unauthorized")
                return
            self.ban_list.record_success(ip)

        # [防护3] Device-Id 必须为合法 MAC 格式
        if not is_valid_mac(device_id):
            banned = self.ban_list.record_fail(ip)
            print(f"[防护] {ip} Device-Id 格式非法 ({device_id})，断开 (触发封禁={banned})")
            await websocket.close(1008, "invalid device id")
            return

        self.ban_list.record_success(ip)
        print(f"设备连接: {addr} Device-Id={device_id} Client-Id={client_id} Protocol={protocol_version}")

        try:
            hello_msg = await asyncio.wait_for(websocket.recv(), timeout=10.0)
        except asyncio.TimeoutError:
            print(f"设备 {device_id} 握手超时，断开连接")
            await websocket.close()
            return
        except Exception as e:
            print(f"设备 {device_id} 握手异常: {e}")
            return

        if isinstance(hello_msg, bytes):
            print(f"设备 {device_id} 未发送 hello 握手（收到二进制数据），断开连接")
            await websocket.close()
            return

        try:
            hello_data = json.loads(hello_msg)
        except json.JSONDecodeError:
            print(f"设备 {device_id} hello 消息解析失败，断开连接")
            await websocket.close()
            return

        if hello_data.get("type") != "hello":
            print(f"设备 {device_id} 首条消息非 hello（type={hello_data.get('type')}），断开连接")
            await websocket.close()
            return

        audio_params = hello_data.get("audio_params", {})
        uplink_sr = audio_params.get("sample_rate", 16000)
        uplink_frame_ms = audio_params.get("frame_duration", 60)

        settings = get_settings()
        downlink_sr = settings.tts_output_sample_rate
        downlink_frame_ms = settings.opus_frame_duration_ms

        hello_response = json.dumps({
            "type": "hello",
            "transport": "websocket",
            "audio_params": {
                "format": "opus",
                "sample_rate": downlink_sr,
                "channels": 1,
                "frame_duration": downlink_frame_ms
            },
            "session_id": str(uuid.uuid4())
        }, separators=(',', ':'))

        await websocket.send(hello_response)
        print(f"设备 {device_id} 握手成功 (上行: {uplink_sr}Hz/{uplink_frame_ms}ms, 下行: {downlink_sr}Hz/{downlink_frame_ms}ms)")

        device_id = device_identity.store.normalize_device_code(device_id)
        session = DeviceSession(
            websocket, device_id, client_id, protocol_version,
            self.assistant, uplink_sr, uplink_frame_ms, downlink_sr, downlink_frame_ms
        )
        if authenticated:
            session.speaker = "unbound_" + device_id.replace(":", "")
        # 学习数据的学生标识：优先 header/hello 里带的 speaker，校验不过就用默认 child_01
        speaker = (headers.get("Speaker-Id") or hello_data.get("speaker") or "").strip()
        if not authenticated and re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", speaker or ""):
            session.speaker = speaker
        # 家长端绑定过设备时以绑定的 child_id 为准：家长端与设备共用同一份学习数据
        try:
            from src.parent import store as parent_store
            bound_child = parent_store.child_id_of_device(device_id)
            if bound_child:
                session.speaker = bound_child
            parent_store.touch_device(device_id)
        except Exception as e:
            print(f"[家长端] 设备绑定信息读取失败: {e}")
            if authenticated:
                await websocket.close(1008, "binding storage unavailable")
                return
        session.device_authenticated = authenticated
        session.device_id = device_identity.store.normalize_device_code(device_id)
        previous = device_identity.install_session(self.sessions, session)
        if previous is not None and previous is not session:
            previous.connected = False
            try:
                await previous.websocket.close(1000, "replaced by authenticated reconnect")
            except Exception:
                pass

        try:
            payload = XiaozhiProtocol.build_llm_emotion(Emotion.IDLE)
            await websocket.send(payload)
        except Exception:
            pass

        # 握手后立刻铺一版待机页（天气在后台线程取，不阻塞握手）
        self._schedule_idle(session, delay=0.5)

        sender_task = asyncio.create_task(self.play_audio_queue(session))
        idle_task = asyncio.create_task(self.idle_checker(session))

        try:
            async for msg in websocket:
                if isinstance(msg, bytes):
                    await self.handle_audio_frame(session, msg)
                else:
                    await self.handle_control(session, msg)
        except websockets.exceptions.ConnectionClosed:
            print(f"设备 {device_id} 已断开")
        except Exception as e:
            print(f"设备 {device_id} 错误: {e}")
        finally:
            if session.dictation is not None:
                try:
                    await session.dictation.finish("disconnected")
                except Exception as exc:
                    print(f"[音频听写] 断线收尾失败: {exc}")
            # 设备断开时把没结算的学习会话落盘（reason=disconnected），避免丢记录
            if session.study_session is not None:
                try:
                    session.study_session.finish("disconnected")
                except Exception as e:
                    print(f"[学习] 断线结算失败: {e}")
                session.study_session = None
            self._cancel_study_task(session)
            self._cancel_tts_speak(session)
            session.connected = False
            device_identity.remove_session(self.sessions, session)
            try:
                device_identity.clear_pairing(session.device_id, session.connection_id)
            except Exception:
                print("[配对] 断线配对状态清理失败")
            sender_task.cancel()
            idle_task.cancel()
            session.clear_queue()
            if session.cloud_asr_client:
                try:
                    await session.cloud_asr_client.stop()
                except Exception:
                    pass
                session.cloud_asr_client = None
            print(f"设备 {device_id} 会话已清理")

    async def handle_control(self, session, message):
        try:
            data = json.loads(message)
        except json.JSONDecodeError:
            return

        try:
            await self._dispatch_control(session, data)
        except Exception as e:
            # 单条控制消息处理异常只记日志, 不向上抛出炸断整个设备连接
            print(f"[控制消息处理错误] Device={session.device_id} Error: {e}")
            import traceback
            traceback.print_exc()

    async def _dispatch_control(self, session, data):
        if not session.connected:
            return
        msg_type = data.get("type")

        if msg_type == "listen":
            state = data.get("state")
            if state == "detect":
                if session.speak_task is not None:
                    self._cancel_tts_speak(session)
                    session.clear_queue()
                    session.opus_encoder.reset()
                    session.tts_guard_until = 0.0
                wake_text = data.get("text", "")
                print(f"\n[设备唤醒] Device={session.device_id} 唤醒词: {wake_text}")
                session.is_awake = True
                session.is_processing = True
                session.last_interaction_time = time.time()
                try:
                    payload = XiaozhiProtocol.build_llm_emotion(Emotion.CHAT)
                    await session.websocket.send(payload)
                except Exception:
                    pass

                async def reply_wake_word():
                    try:
                        loop = asyncio.get_running_loop()
                        loop_thread_id = threading.get_ident()

                        def tts_cb(pcm_bytes):
                            if not session.connected:
                                return
                            try:
                                opus_frames = session.opus_encoder.feed(pcm_bytes)
                                for frame in opus_frames:
                                    if threading.get_ident() == loop_thread_id:
                                        # 事件循环线程内同步回调 (如 TTS 缓存命中): 直接入队, 保证帧序
                                        session.audio_queue.put_nowait(frame)
                                    else:
                                        # 工作线程回调: 线程安全调度入队
                                        loop.call_soon_threadsafe(session.audio_queue.put_nowait, frame)
                            except Exception as e:
                                print(f"[Opus编码错误] {e}")

                        session.opus_encoder.reset()
                        await session.audio_queue.put(XiaozhiProtocol.build_tts_state("start"))

                        reply_text = "小主人你好呀，有什么吩咐吗？"
                        print(f"[AI]: {reply_text}")
                        await session.audio_queue.put(
                            XiaozhiProtocol.build_tts_state("sentence_start", reply_text)
                        )
                        if hasattr(session.assistant.tts_voice, 'generate_speech_async'):
                            await session.assistant.tts_voice.generate_speech_async(
                                reply_text, tts_cb, session.downlink_sample_rate
                            )
                        else:
                            await loop.run_in_executor(
                                None, session.assistant.tts_voice.generate_speech,
                                reply_text, tts_cb, session.downlink_sample_rate
                            )

                        remaining = session.opus_encoder.flush()
                        for frame in remaining:
                            session.audio_queue.put_nowait(frame)
                        await session.audio_queue.put(XiaozhiProtocol.build_tts_state("stop"))
                    except Exception as e:
                        print(f"唤醒回复错误: {e}")
                    finally:
                        while not session.audio_queue.empty() and session.connected:
                            await asyncio.sleep(0.5)
                        session.last_interaction_time = time.time()
                        session.is_processing = False
                        print("\n>>> 系统已唤醒，请直接说出指令 (30秒内无操作将自动休眠)...")

                asyncio.create_task(reply_wake_word())
            elif state == "start":
                mode = data.get("mode", "auto")
                print(f"\n[开始监听] Device={session.device_id} Mode={mode}")
                session.is_awake = True
                # 设备上报"已开始监听"即视为一次交互：固件 CONFIG_SEND_WAKE_WORD_DATA 关闭时，
                # 唤醒不会走 listen/detect 分支，计时在这里不刷新的话，设备待机超 30 秒后
                # 一唤醒就会被 idle_checker 在 1 秒内打回待机（体感：唤不醒 + 反复提示音）。
                session.last_interaction_time = time.time()
                # 放歌中设备进入聆听（喊唤醒词唤醒）：先暂停音乐，避免"边放边听"
                self._pause_music(session, "设备开始聆听")
                # TTS 播放中 (如唤醒欢迎语) 不重置上行状态, 避免播放期间环境音被当作指令提交打断播放
                if not session.is_processing:
                    # 打断续接：紧跟在 wake_word 打断之后的 listen start 不重建 ASR，
                    # 让用户"喊完唤醒词马上接着说"的内容继续进同一个识别流，不丢开头。
                    keep_asr = (
                        time.time() < session.asr_keep_until
                        and session.cloud_asr_client is not None
                        and session.cloud_asr_client.is_running
                    )
                    session.asr_keep_until = 0.0
                    session.buffer = bytearray()
                    session.silent_duration = 0.0
                    session.last_partial_text = ""
                    if keep_asr:
                        print("[打断续接] 复用现有 ASR 会话，保留打断瞬间的语音")
                    else:
                        session.reset_asr()
                        # 立刻预热豆包 ASR 连接：否则用户开口后的第一段音频会在
                        # WS 握手期间被丢弃，表现为"上一轮答完紧接着说话识别不到"。
                        await session.prewarm_cloud_asr()
            elif state == "stop":
                print(f"\n[停止监听] Device={session.device_id}")

        elif msg_type == "abort":
            reason = data.get("reason", "")
            print(f"\n[打断] Device={session.device_id} Reason={reason}")
            if session.dictation is not None:
                await session.dictation.control("pause")
            self._cancel_tts_speak(session)
            # 学习/故事播报走的是另一条通道：不在这里掐掉，正在讲的台词会继续推流，
            # 和"退出"后设备自己的提示音叠在一起（实测就是两股声音混在一起）。
            self._cancel_study_speak(session)
            session.clear_queue()
            session.opus_encoder.reset()
            session.is_processing = False
            session.tts_guard_until = 0.0
            # 唤醒词打断：设备紧接着会发 listen start。这里标一个续接窗口，
            # 让那次 listen start 复用现有 ASR，而不是重建后把打断瞬间说的话丢掉。
            if reason == "wake_word_detected":
                session.asr_keep_until = time.time() + 8.0
            # 放歌中被打断：只暂停、不停止；等这一轮回答完自动从暂停处续播。
            # 只有用户明确说"停下"才会真正停止（见 handle_voice_command）。
            self._pause_music(session, "被打断")
            try:
                await session.websocket.send(XiaozhiProtocol.build_tts_state("stop"))
            except Exception:
                pass

        elif msg_type == "pairing.start":
            request_id = data.get("request_id", "")
            if not isinstance(request_id, str) or not request_id.isdigit() or len(request_id) > 32:
                return
            busy = (session.dictation is not None or session.study_session is not None
                    or session.is_processing or session.music_task is not None
                    or session.speak_task is not None or not session.audio_queue.empty())
            if not session.device_authenticated or busy:
                await session.websocket.send(json.dumps({"type": "pairing.error", "request_id": request_id, "message": "设备未认证或正在使用，请稍后重试"}))
                return
            try:
                result = device_identity.create_pairing(session.device_id, session.connection_id)
            except ValueError:
                await session.websocket.send(json.dumps({"type": "pairing.error", "request_id": request_id, "message": "设备已绑定或未完成登记，请先核对设备"}))
                return
            session.ui_scene = "pairing"
            session.pairing_until = result["expires_at"]
            await session.websocket.send(json.dumps({"type": "pairing.code", "request_id": request_id, **result}))

        elif msg_type == "pairing.cancel":
            device_identity.clear_pairing(session.device_id, session.connection_id)
            session.pairing_until = 0.0
            self._schedule_idle(session, delay=0)

        elif msg_type == "dictation.ready":
            session.dictation_supported = data.get("version") == 1

        elif msg_type == "dictation.rejected":
            controller = session.dictation
            if controller is not None and data.get("session_id") == controller.model.task["session_id"]:
                await controller.finish("device_busy")

        elif msg_type == "dictation.played":
            if session.dictation is not None:
                await session.dictation.played(data)

        elif msg_type == "dictation.control":
            controller = session.dictation
            if controller is not None and data.get("session_id") == controller.model.task["session_id"]:
                if data.get("action") == "end":
                    await controller.control("end")

        elif msg_type == "config.sync":
            # 设备/OTA 拉配置：下发年级、教材、单元、音量 + 今天的词数与进度
            await self._handle_config_sync(session, data)

        elif msg_type == "study.start":
            if session.dictation is not None:
                return
            await self._handle_study_start(session, data)

        elif msg_type == "study.answer":
            await self._handle_study_answer(session, data)

        elif msg_type == "study.end":
            await self._handle_study_end(session, data)

        elif msg_type == "tts.speak":
            if session.dictation is not None:
                return
            await self._handle_tts_speak(session, data)

        elif msg_type == "hello":
            pass
        else:
            print(f"[未知消息] Device={session.device_id} Type={msg_type} Data={data}")

    def _cancel_tts_speak(self, session):
        """取消朗读并使尚未返回的线程回调失效。"""
        session.speak_generation += 1
        task = session.speak_task
        session.speak_task = None
        if task is not None:
            task.cancel()
            session.is_processing = False

    async def _handle_tts_speak(self, session, data):
        text = data.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            print("[故事朗读] 忽略无效文本（需为 1–2000 字符）")
            return
        if (session.is_processing or session.study_session is not None
                or session.speak_task is not None):
            print("[故事朗读] 当前正在播报或学习，请结束后重试")
            return
        self._pause_music(session, "故事朗读")
        session.is_processing = True
        session.is_awake = True
        session.last_interaction_time = time.time()
        session.speak_generation += 1
        generation = session.speak_generation
        session.speak_task = asyncio.create_task(
            self._run_tts_speak(session, text.strip(), generation)
        )

    async def _run_tts_speak(self, session, text, generation):
        """使用配置中的小布音色，依次入队字幕、音频和 stop。"""
        loop = asyncio.get_running_loop()
        loop_thread_id = threading.get_ident()

        def current():
            return session.connected and session.speak_generation == generation

        def enqueue_pcm(pcm):
            # 编码也留在事件循环线程，避免 abort 重置编码器时旧线程仍在使用它。
            def enqueue():
                if current():
                    for frame in session.opus_encoder.feed(pcm):
                        session.audio_queue.put_nowait(frame)
            if threading.get_ident() == loop_thread_id:
                enqueue()
            else:
                loop.call_soon_threadsafe(enqueue)

        try:
            session.opus_encoder.reset()
            session.audio_queue.put_nowait(XiaozhiProtocol.build_tts_state("start"))
            session.audio_queue.put_nowait(XiaozhiProtocol.build_tts_state("sentence_start", text))
            voice = session.assistant.tts_voice
            if hasattr(voice, "generate_speech_async"):
                await voice.generate_speech_async(text, enqueue_pcm, session.downlink_sample_rate)
            else:
                await asyncio.to_thread(voice.generate_speech, text, enqueue_pcm, session.downlink_sample_rate)
            # 工作线程的末次回调可能已排队但尚未执行，先让出一次事件循环再 flush。
            await asyncio.sleep(0)
            if not current():
                return
            for frame in session.opus_encoder.flush():
                session.audio_queue.put_nowait(frame)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[故事朗读失败] {type(e).__name__}")
        finally:
            if current():
                session.audio_queue.put_nowait(XiaozhiProtocol.build_tts_state("stop"))
                try:
                    while not session.audio_queue.empty() and current():
                        await asyncio.sleep(0.05)
                finally:
                    if current():
                        session.speak_task = None
                        session.is_processing = False
                        session.last_interaction_time = time.time()
                        session.tts_guard_until = time.time() + 0.4
                        if session.music_task is not None and session.music_paused:
                            self._resume_music(session, "故事播完，继续播放")
                        else:
                            self._schedule_idle(session, delay=10.0)

    # ==========================================================
    # 音乐播放 / 暂停续播 / 语音音量控制
    # ==========================================================
    def _pause_music(self, session, why):
        """暂停（不是停止）音乐：等这一轮回答完、或识别为误唤醒后自动续播。

        这块板子没有 AEC（NoAudioCodecDuplex 无回放参考通道），喇叭里的音乐
        会回灌到麦克风里被设备端唤醒词误命中，表现为"被自己放的音乐打断"。
        这里统一改成"暂停 + 无人应答就自动续播"，让误唤醒不再终结播放。
        """
        if session.music_task is None or session.music_paused:
            return
        session.music_paused = True
        session.music_resume_pending = True
        session.music_paused_since = time.time()
        session.music_pause_voice_seen = False
        # 关键：立刻清空已排队的音乐帧。否则设备端还会把队列里积压的音频播完
        # （实测能继续响 4~5 秒），这段音乐又被麦克风听回去，被 ASR 转成
        # "停止播放"之类的假指令，导致"喊一声小布就把歌彻底停了"。
        session.clear_queue()
        self._push_ui_nowait(session, "music", kind=session.media_kind, playing=False)
        print(f"\n[音乐暂停] {why}；将自动续播（明确说\"停下\"才真停）")

    def _resume_music(self, session, why):
        """从暂停处续播。_music_loop 检测到暂停标志消失后会补发 tts start
        把设备重新拉回 Speaking（固件只在 Speaking 才播下行音频）。"""
        if session.music_task is None:
            return
        if session.study_session is not None:
            # 学习/故事进行中绝不恢复背景音乐：音乐和故事 TTS 是两个独立的下行源，
            # 一起推流就会叠成两股声音（实测听着像"有人在背景里唱歌"）。
            print(f"[音乐续播] 跳过（学习进行中）：{why}")
            return
        session.music_paused = False
        session.music_resume_pending = False
        session.music_pause_voice_seen = False
        session.last_interaction_time = time.time()
        self._push_ui_nowait(session, "music", kind=session.media_kind, playing=True)
        print(f"\n[音乐续播] {why}")

    # 放歌期间允许继续走指令流程的关键词（其余文本一律当音乐回灌丢弃）。
    _MUSIC_CMD_HINTS = (
        "小布", "停下", "停止", "停一下", "暂停", "别放", "不要放", "关掉", "关闭",
        "继续", "接着", "续播", "音量", "声音", "大声", "小声", "大点", "小点",
        "静音", "太吵", "太响", "调大", "调小", "最大", "最小",
    )

    @classmethod
    def _looks_like_music_command(cls, text):
        if not text:
            return False
        s = text.strip()
        return any(hint in s for hint in cls._MUSIC_CMD_HINTS)

    async def handle_voice_command(self, session, text, tts_callback):
        """处理"停歌 / 续播 / 调音量"这类本地可判定的指令。

        不走大模型的原因：零延迟、不消耗免费额度、行为确定。
        命中返回 True（调用方直接 return，不再走 ASR→LLM 流程）。
        """
        if not text:
            return False

        # 与主流程一致：没唤醒就不响应。否则设备待机时"环境里随口一句
        # '你声音小一点'"也会被当成指令去改音量。
        if not session.is_awake or not session.connected:
            return False

        if device_identity.is_pairing_phrase(text):
            if (not session.device_authenticated or session.dictation is not None
                    or session.study_session is not None or session.music_task is not None):
                await self.speak_short(session, "请先完成设备登记并结束当前任务，再开启配对。", tts_callback)
                return True
            session.is_processing = False
            await session.websocket.send(json.dumps({"type": "pairing.request"}))
            return True

        cmd = text.strip()
        has_music = session.music_task is not None

        # ---- 停止音乐：必须明确说"停"，普通对话里带"停"字不算 ----
        # 前缀允许带上唤醒词（ASR 常把"小布小布，停下"整句一起识别出来）；
        # 只用 ^ 锚定的动词开头，避免"停车场怎么走"这类句子误触发。
        stop_patterns = [
            r"^(小布小布|小布|你好小布|嘿小布|小布在吗|喂)?(请|帮我|给我|先|麻烦)?"
            r"(停止|停下|停一下|停下来|停掉|别放|不要放|暂停)(音乐|歌|播放|一下)?",
            r"^(关闭|关掉)(音乐|歌|播放)",
            r"^(退出|结束)(音乐|播放|放歌)",
        ]
        if has_music and any(re.search(p, cmd) for p in stop_patterns):
            await self.stop_music(session, "好的，音乐已停止。", tts_callback=tts_callback)
            return True

        # ---- 续播 ----
        if has_music and re.search(r"(继续|接着|接着放|继续播放|续播)", cmd):
            if session.music_paused:
                session.music_resume_pending = False
                await self.speak_short(session, "好的，继续播放。", tts_callback)
                # 确认语先入队、音乐帧随后入队，队列 FIFO 保证"先说话再续播"
                self._resume_music(session, "用户要求继续播放")
            return True

        # ---- 音量调节 ----
        # 具体判断交给 _parse_volume 做整句匹配（而不是"包含关键字"），
        # 避免「我们一起来大声读书吧」这类正常句子被误判成调音量。
        if len(cmd) <= 20:
            target = self._parse_volume(cmd, session.device_volume)
            if target is not None:
                session.device_volume = target
                await self.set_device_volume(session, target)
                await self.speak_short(session, f"好的，音量调到{target}。", tts_callback)
                # 调音量不算"要求停止"：放歌中调完自动接着放
                if has_music and session.music_paused:
                    self._resume_music(session, "调完音量，自动继续播放")
                return True

        return False

    def _parse_volume(self, cmd, current):
        """把"调到50 / 大一点 / 最大声"解析成 0-100 的绝对音量。

        采用"整句匹配"而不是"包含关键字"：否则「我们一起来大声读书吧」
        这类正常句子会被误判成调音量。匹配不上返回 None，交回大模型回答。
        """
        s = re.sub(r"[。！？!?，,、~～\s]", "", cmd)
        prefix = (r"^(小布小布|小布|你好小布|嘿小布|小布在吗|喂)?"
                  r"(请|帮我|给我)?(你)?(说话)?(把)?")
        tail = r"(吧|啊|呀|哦|嘛)?$"

        # 绝对音量：调到50 / 音量调到 30 / 音量50 / 调到最大
        for p in (
            r"(音量|声音)(调到|调成|调至|设为|设置为|开到)(\d{1,3})",
            r"(调到|调成|调至|设为|设置为|开到)(\d{1,3})",
            r"(音量|声音)(\d{1,3})",
        ):
            m = re.search(p, s)
            if m:
                return max(0, min(100, int(m.group(m.lastindex))))
        if re.search(r"(最大|全开|最高)$", s):
            return 100
        if re.search(r"(静音|最小|最低|关掉声音)$", s):
            return 0

        # 相对调节：整句就是一个"大一点/小一点"短语
        if re.fullmatch(
            prefix + r"(音量|声音)?(调|开)?(大|高|响)(声)?(一?点|一些|些|点儿)?(声)?" + tail, s
        ):
            return min(100, current + 20)
        if re.fullmatch(
            prefix + r"(音量|声音)?(调|关)?(小|低|轻)(声)?(一?点|一些|些|点儿)?(声)?" + tail, s
        ):
            return max(0, current - 20)

        # 抱怨式："太吵了""声音太大了"→ 调小；"声音太小了"→ 调大
        if re.fullmatch(prefix + r"(太吵|太响|太大声|声音太大|声音太响)了?" + tail, s):
            return max(0, current - 20)
        if re.fullmatch(prefix + r"(声音太小|太小声|声音太小了|听不见)" + tail, s):
            return min(100, current + 20)
        return None

    async def set_device_volume(self, session, volume):
        """通过 MCP 调设备端 self.audio_speaker.set_volume（固件现成工具，无需改固件）。"""
        payload = json.dumps(
            {
                "type": "mcp",
                "payload": {
                    "jsonrpc": "2.0",
                    "method": "tools/call",
                    "params": {
                        "name": "self.audio_speaker.set_volume",
                        "arguments": {"volume": int(volume)},
                    },
                    "id": 1,
                },
            },
            separators=(",", ":"),
        )
        try:
            await session.websocket.send(payload)
            print(f"[音量] 已下发设备音量 = {volume}")
        except Exception as e:
            print(f"[音量] 下发失败: {e}")

    async def speak_short(self, session, text, tts_callback, end_state=None):
        """播一句短回复（用于指令确认）。不占用 is_processing，不打断音乐状态。

        end_state=None 时自动判断：仍有音乐在放就不发 tts stop。
        原因是固件只在 kDeviceStateSpeaking 才把下行音频入队
        (application.cc: OnIncomingAudio)，发了 stop 会掉回 Listening，
        后续续播的音乐帧会被整段丢弃（听感：续播没声音）。

        另外按合成音频时长设置 tts_guard_until：这块板没有 AEC，喇叭里的
        确认语会回灌麦克风被 ASR 当成新指令（"好的，音量调到90" → 又触发
        一次音量指令，无限循环），这段窗口内必须屏蔽上行音频。
        """
        if end_state is None:
            end_state = session.music_task is None

        pcm_total = [0]

        def counting_cb(pcm):
            pcm_total[0] += len(pcm)
            if tts_callback:
                tts_callback(pcm)

        try:
            await session.audio_queue.put(XiaozhiProtocol.build_tts_state("start"))
            await session.audio_queue.put(XiaozhiProtocol.build_tts_state("sentence_start", text))
            await asyncio.to_thread(
                session.assistant.tts_voice.generate_speech,
                text,
                counting_cb,
                session.downlink_sample_rate,
            )
            for frame in session.opus_encoder.flush():
                session.audio_queue.put_nowait(frame)
            if end_state:
                await session.audio_queue.put(XiaozhiProtocol.build_tts_state("stop"))
        except Exception as e:
            print(f"[短回复异常] {e}")

        # 16bit 单声道 PCM → 字节数 / (2 * 采样率) = 秒数；再留 0.6 秒余量
        seconds = pcm_total[0] / (2.0 * max(1, session.downlink_sample_rate))
        session.tts_guard_until = max(session.tts_guard_until, time.time() + seconds + 0.6)

    async def start_music(self, session, filepath):
        """开始播放音乐。同一时刻只允许一首，重复点歌会替换旧的。"""
        await self.stop_music(session, None, quiet=True)
        session.music_file = filepath
        session.music_pos = 0
        session.music_paused = False
        session.music_resume_pending = False
        session.music_paused_since = 0.0
        session.music_pause_voice_seen = False
        session.media_kind = "song"
        session.music_task = asyncio.create_task(self._music_loop(session))
        await self._push_ui(session, "music", kind="song", playing=True)
        print(f"[音乐开始] {filepath}")

    @staticmethod
    def _music_title(filepath):
        """从音乐文件路径取歌名（去掉目录和扩展名）。"""
        import os
        name = os.path.splitext(os.path.basename(filepath or ""))[0]
        return name or "音乐"

    async def _push_ui(self, session, scene, **fields):
        """下发屏幕场景消息（type=ui）。

        必须在事件循环线程内调用；工作线程请用 _push_ui_threadsafe。
        """
        session.ui_scene = scene
        try:
            await session.audio_queue.put(XiaozhiProtocol.build_ui_scene(scene, **fields))
        except Exception as e:
            print(f"[UI下发失败] scene={scene} {e}")

    def _push_ui_threadsafe(self, session, loop, scene, **fields):
        """工作线程（如 TTS 逐句回调）里下发屏幕消息：先构建，再调度入队。"""
        session.ui_scene = scene
        try:
            payload = XiaozhiProtocol.build_ui_scene(scene, **fields)
            loop.call_soon_threadsafe(session.audio_queue.put_nowait, payload)
        except Exception as e:
            print(f"[UI下发失败] scene={scene} {e}")

    def _push_ui_nowait(self, session, scene, **fields):
        """事件循环线程内的同步下发（不 await，适合暂停/续播这类同步路径）。"""
        session.ui_scene = scene
        try:
            session.audio_queue.put_nowait(XiaozhiProtocol.build_ui_scene(scene, **fields))
        except Exception as e:
            print(f"[UI下发失败] scene={scene} {e}")

    async def _push_idle(self, session, delay=0.0):
        """下发待机页（默认形态）：时间/日期由设备本地时钟生成，这里只给
        天气、励志语、最近闹钟。delay 用于"回答完先把字幕留 10 秒再回待机"。"""
        if delay > 0:
            await asyncio.sleep(delay)
        # 学习会话进行中不切待机：开课前排的 idle 任务可能正好落在答题中间
        if (not session.connected or session.is_processing
                or session.music_task is not None or session.study_session is not None
                or session.dictation is not None or session.pairing_until > time.time()):
            return
        loop = asyncio.get_running_loop()
        weather = await loop.run_in_executor(None, _fetch_weather, IDLE_CITY)
        # 天气查询可能耗时数秒，其间设备已经开始学习或播报；下发前再次核对。
        if (not session.connected or session.is_processing
                or session.music_task is not None or session.study_session is not None
                or session.dictation is not None or session.pairing_until > time.time()):
            return
        import datetime as _dt
        quote = IDLE_QUOTES[_dt.date.today().toordinal() % len(IDLE_QUOTES)]
        session.idle_since = time.time()
        await self._push_ui(
            session, "idle", city=IDLE_CITY, weather=weather, quote=quote, alarm=IDLE_ALARM
        )

    def _schedule_idle(self, session, delay=10.0):
        """后台计划一次回到待机页（10 秒 = 字幕保留时间）。"""
        if not session.connected:
            return
        try:
            asyncio.create_task(self._push_idle(session, delay))
        except Exception as e:
            print(f"[待机页调度失败] {e}")

    # ==========================================================
    # 小老师学习会话（study.start / study.answer / study.end / study.feedback）
    # ==========================================================
    @staticmethod
    def _study_timeout_sec():
        return float(get_settings().study_timeout_sec)

    def _cancel_study_task(self, session):
        """取消当前会话的超时/推进任务（作答、重播、结束前都先取消，避免旧任务抢跑）。"""
        task = session.study_task
        session.study_task = None
        if task is not None and not task.done():
            try:
                task.cancel()
            except Exception:
                pass

    def _arm_study_task(self, session, study, delay, generation, kind):
        """安排一次会话内动作：timeout=升提示，advance=下一词，finish=结算。"""
        self._cancel_study_task(session)
        if not session.connected or not study.active:
            return
        session.study_task = asyncio.create_task(
            self._study_tick(session, study, delay, generation, kind)
        )

    async def _study_tick(self, session, study, delay, generation, kind):
        """到点执行；执行前复核「还是同一场、还是同一个状态」，防过期任务误触发。"""
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if session.study_session is not study or not session.connected:
            return
        if kind != "finish" and (not study.active or study.generation != generation):
            return
        session.study_task = None

        if kind == "finish":
            await self._finish_study(session, "completed")
            return
        if kind == "timeout":
            fb = study.hint()
            if fb:
                await self._deliver_study_feedback(session, study, fb)
            return
        # kind == "advance"
        q = study.advance()
        if q is None:
            await self._finish_study(session, "completed")
        else:
            await self._push_study_question(session, q=q)

    async def _handle_config_sync(self, session, data):
        """设备拉配置：返回 grade / textbook_id / unit_id / volume / speed + 学习计划。"""
        plan = store.load_plan(session.speaker)
        payload = {
            "type": "config.sync",
            "data": {
                "speaker": session.speaker,
                "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "config_version": int(time.time()),
                "grade": plan["grade"],
                "textbook_id": plan["textbook"],
                "unit_id": plan.get("unit"),
                "volume": session.device_volume,
                "speed": 1.0,
                "daily_words": plan["daily_words"],
                "order": plan["order"],
                "cursor": plan.get("cursor", 0),
                "study": {
                    "question_style": judge.grade_style(plan["grade"]),
                    "spelling": judge.spelling_required(plan["grade"]),
                    "hint_levels": 3,
                    "timeout_sec": self._study_timeout_sec(),
                },
            },
        }
        try:
            await session.websocket.send(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            )
            print(f"[配置下发] Device={session.device_id} speaker={session.speaker} "
                  f"grade={plan['grade']} textbook={plan['textbook']}")
        except Exception as e:
            print(f"[配置下发失败] {e}")

    async def _handle_study_start(self, session, data):
        """开始一轮学习：取今天的词 → 新词先讲故事 → 讲完自动接小老师考词。

        分工（产品定稿）：
          · 新词：故事阶段，小布讲到词就卡壳求助，孩子当小老师教它，然后弹词卡；
            这里的判定只决定小布怎么回应，不落盘、不进 SRS；
          · 考词：小老师阶段，刚讲的新词趁热考一遍，到期复习词排在后面。
        两个阶段共用同一个 session_id 和同一个 study_task 槽，设备侧无感知。
        """
        if session.speak_task is not None:
            self._cancel_tts_speak(session)
            session.clear_queue()
            session.opus_encoder.reset()
        # 开课前先停背景音乐：音乐是独立的下行源，不暂停就会和故事 TTS 同时推流，
        # 孩子听到的是"故事 + 歌"混在一起（这也是"两股声音"的来源之一）。
        self._pause_music(session, "开始学习")
        if session.study_session is not None:
            try:
                session.study_session.finish("restarted")
            except Exception as e:
                print(f"[学习] 旧会话结算失败: {e}")
            session.study_session = None
            self._cancel_study_task(session)
        # 重启也算一次换场：上一轮在途的播报必须当场掐掉，
        # 否则"新一轮开场白"会和"上一轮没播完的台词"同时响。
        self._cancel_study_speak(session)
        session.story_mode = False

        plan, words = store.build_daily_words(session.speaker)
        _, pool = store.load_pool(session.speaker)
        session.study_plan = plan
        session.study_words = list(words)
        session.study_new_words = [w for w in words if (w.get("source") or "new") != "review"]
        session.study_review_words = [w for w in words if (w.get("source") or "new") == "review"]
        session.study_pool = pool or words
        session_id = str(data.get("session_id") or "") or None
        session.last_interaction_time = time.time()
        # 包括空词表重启，都应移除上一轮学习的识别上下文。
        session.reset_asr()

        if not words:
            await self._study_speak(session, "我还没拿到今天的单词表，先让老师帮我加几个词吧。")
            return

        print(f"[学习] 开始会话 speaker={session.speaker} grade={plan.get('grade')} "
              f"新词={len(session.study_new_words)} 复习={len(session.study_review_words)} "
              f"故事={'开' if get_settings().story_enabled else '关'}")

        if words and get_settings().story_enabled:
            await self._start_story_stage(session, session_id)
            return
        # 只有复习词（或故事开关关闭）：直接进小老师，保持旧行为
        await self._enter_teacher_stage(session, session_id, opening=True)

    # ------------------------------------------------------------------
    # 阶段一：故事学新词
    # ------------------------------------------------------------------
    async def _start_story_stage(self, session, session_id=None):
        """生成剧本并播第一拍。剧本一次生成、整段复用，讲解途中不再请求 LLM。"""
        settings = get_settings()
        words = list(session.study_words)
        grade = session.study_plan.get("grade") or 3
        loop = asyncio.get_running_loop()

        # 先占用会话并推场景，避免设备的2.5秒兜底重复开局；退出也能立即取消开场。
        script = story_script.build_script(session.study_plan, words, grade, use_llm=False)
        story = story_session.StorySession(
            session.speaker, session.study_plan, script, words, session_id=session_id,
            interactive=settings.story_interactive,
        )
        session.story_mode = True
        session.study_session = story
        await self._push_ui(session, "story", session_id=story.session_id,
                            title=story.title, line="小老师，陪小布去森林找朋友吧！",
                            index=1, total=story.total)
        gen_future = None
        if settings.story_use_llm:
            gen_future = loop.run_in_executor(
                None, lambda: story_script.build_script(session.study_plan, words, grade, use_llm=True)
            )
        seconds = await self._study_speak(
            session, "我们先去故事里认识几个词。等我忘了，你就当小老师提醒我，好不好？",
            voice=settings.story_tts_voice or None, speech_rate=settings.story_speech_rate,
        )
        if gen_future is not None:
            try:
                generated = await asyncio.wait_for(gen_future, timeout=settings.story_llm_timeout_sec)
                if generated and generated.get("beats"):
                    script = generated
            except Exception:
                pass  # 故事生成失败不影响已准备好的情境剧本。
        await asyncio.sleep(seconds)
        if session.study_session is not story or not session.connected:
            return  # 退出/重开后的旧开场不能复活。
        story.title = script.get("title") or story.title
        story.beats = script.get("beats") or story.beats
        print(f"[故事] 开始 {story.session_id}《{story.title}》共 {story.total} 幕，"
              f"词：{[w.get('en') for w in words]}")
        # 故事阶段也要听孩子跟读和「下一个/不听了」，先把云端 ASR 连接建起来
        await session.prewarm_cloud_asr()
        await self._push_story(session, story)

    def _arm_story_task(self, session, story, delay, kind):
        """安排故事阶段的下一个动作：reveal=揭晓词卡，next=下一拍。"""
        self._cancel_study_task(session)
        if not session.connected or not story.active:
            return
        session.study_task = asyncio.create_task(
            self._story_tick(session, story, delay, story.generation, kind)
        )

    async def _story_tick(self, session, story, delay, generation, kind):
        """到点推进故事；执行前复核会话与代数，防止旧任务抢拍。"""
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if session.study_session is not story or not session.connected:
            return
        if story.generation != generation:
            return
        session.study_task = None

        if kind == "reveal":
            if story.reveal() is None:
                # 状态对不上（当前幕没有词）：跳到下一拍，别在原地反复重播
                if story.next_beat() is None:
                    await self._finish_story_stage(session, "completed")
                    return
            await self._push_story(session, story)
            return
        if story.next_beat() is None:
            await self._finish_story_stage(session, "completed")
            return
        await self._push_story(session, story)

    async def _push_story(self, session, story):
        """下发当前拍（故事 / 词卡）→ 播报 → 排下一拍。"""
        if not story.active:
            await self._finish_story_stage(session, "completed")
            return
        settings = get_settings()
        ui = dict(story.ui_fields())
        scene = ui.pop("scene", "story")
        await self._push_ui(session, scene, **{k: v for k, v in ui.items() if v is not None})

        is_line = story.phase == story_session.PHASE_LINE
        # 讲故事用故事音色、语速偏慢；词卡读得更慢，方便孩子跟读
        rate = settings.story_speech_rate if is_line else settings.story_word_speech_rate
        seconds = await self._study_speak(
            session, story.speak_text(),
            voice=settings.story_tts_voice or None, speech_rate=rate,
        )

        # 播报期间可能已被"退出/换拍"顶掉，别给已经作废的会话排下一拍
        if session.study_session is not story or not session.connected:
            return

        if is_line and story.has_reveal():
            if getattr(story, "interactive", True):
                # 卡壳提问之后留时间让孩子回答；孩子开口会提前推进（见 _handle_story_text）
                self._arm_story_task(
                    session, story, seconds + float(settings.story_ask_sec), "reveal"
                )
            else:
                self._arm_story_task(session, story, seconds + 0.25, "reveal")
        elif story.phase == story_session.PHASE_REVEAL:
            # 词卡停留 = 跟读窗口；孩子开口会提前推进（见 _handle_story_text）
            self._arm_story_task(
                session, story, seconds + float(settings.story_echo_sec), "next"
            )
        else:
            self._arm_story_task(session, story, seconds + 0.4, "next")

    async def _finish_story_stage(self, session, reason="completed"):
        """故事阶段收尾：正常播完切小老师；中途退出直接回待机（不落盘）。"""
        story = session.study_session
        self._cancel_study_task(session)
        if story is None:
            return
        if reason == "completed":
            summary = story.finish("completed")
            print(f"[故事] 故事阶段结束 {story.session_id} "
                  f"讲了 {summary['learned']} 个词 / {summary['total']} 幕 "
                  f"（孩子教对 {summary.get('taught', 0)} 个）")
            await self._enter_teacher_stage(session, story.session_id, opening=False)
            return

        # 中途退出：先把在途台词掐断、把已排队的音频扔掉，再播一句短收尾。
        # 顺序不能反——先说话再清队列，收尾话术会被自己清掉；
        # 不清就直接说，正在讲的故事会和收尾话术同时响（两股声音）。
        self._cancel_study_speak(session)
        session.study_session = None
        session.story_mode = False
        # 开课时暂停的音乐不再自动续播：孩子刚说"不听了"，不该紧接着响背景音乐
        session.music_resume_pending = False
        story.finish(reason)
        await self._flush_downlink(session)
        session.reset_asr()
        print(f"[故事] 故事阶段中断 {story.session_id} reason={reason}")
        await self._send_study_exit(session, story.session_id)

    async def _flush_downlink(self, session, wait=0.3):
        """掐掉正在播的下行音频：清本地队列 → 通知设备停 → 重置编码器。

        只发 stop 是不够的：设备端 jitter buffer 里积压的帧还会继续响，
        所以先清本地队列再让出一点时间，让设备把 stop 真正处理掉。
        """
        try:
            session.clear_queue()
            session.opus_encoder.reset()
            await session.audio_queue.put(json.dumps({"type": "tts", "state": "stop", "interrupted": True}))
        except Exception as e:
            print(f"[下行清空失败] {e}")
        if wait:
            await asyncio.sleep(wait)

    # ------------------------------------------------------------------
    # 阶段二：小老师考词
    # ------------------------------------------------------------------
    async def _enter_teacher_stage(self, session, session_id=None, opening=True):
        """进入小老师阶段。词序：故事刚讲的新词在前（趁热考），到期复习词在后。"""
        if session.speak_task is not None:
            self._cancel_tts_speak(session)
        # 故事最后一句可能还在收尾；不掐掉就会和"我来考考你"叠在一起
        self._cancel_study_speak(session)
        session.story_mode = False
        words = list(session.study_new_words) + list(session.study_review_words)
        if not words:
            words = list(session.study_words)
        pool = list(session.study_pool) or words

        study = engine.StudySession(
            session.speaker, session.study_plan, words,
            pool=pool,
            session_id=session_id,
        )
        session.study_session = study
        session.last_interaction_time = time.time()
        print(f"[学习] 进入小老师阶段 {study.session_id} 词数={len(words)}")

        await session.prewarm_cloud_asr()
        if opening:
            await self._push_study_question(session, opening=True)
            return
        # 从故事接过来：不再用「小布又忘词了」的示弱开场，直接承接"你教我的"这个角色
        seconds = await self._study_speak(session, "刚才的故事真好玩！现在我又有点记不住了，小老师，你再教教我，好不好？")
        await asyncio.sleep(seconds)
        if session.study_session is not study or not session.connected:
            return
        await self._push_study_question(session)

    async def _handle_study_answer(self, session, data):
        """设备侧上报的作答（与云端 ASR 路径共用 StudySession，内部做重复抑制）。"""
        study = session.study_session
        if study is None or not study.active:
            return
        # 故事阶段没有「作答」：孩子跟读什么都不能被当成答错记进去
        if session.story_mode:
            return
        sid = str(data.get("session_id") or "")
        if sid and sid != study.session_id:
            print(f"[学习] 忽略过期会话作答 session_id={sid}（当前 {study.session_id}）")
            return
        wid = str(data.get("word_id") or "")
        if wid and wid != study.word_id():
            print(f"[学习] 忽略错位作答 word_id={wid}（当前 {study.word_id()}）")
            return

        text = data.get("answer_text") or data.get("text") or ""
        fb = study.answer(
            text,
            latency_ms=data.get("latency_ms"),
            device_hint=int(data.get("hint_level") or 0),
        )
        if fb is None:
            return
        session.last_interaction_time = time.time()
        self._cancel_study_task(session)
        await self._deliver_study_feedback(session, study, fb)

    async def _handle_study_end(self, session, data):
        study = session.study_session
        if study is None:
            return
        sid = str(data.get("session_id") or "")
        if sid and sid != study.session_id:
            return
        await self._finish_study(session, str(data.get("reason") or "aborted"))

    async def _handle_study_text(self, session, text):
        """ASR 文本进入学习会话；返回 True 表示这句话已被学习流程消费。"""
        study = session.study_session
        if study is None or not study.active:
            return False

        if session.story_mode and isinstance(study, story_session.StorySession):
            return await self._handle_story_text(session, study, text)

        kind = study.classify(text)
        if kind == "end":
            await self._finish_study(session, "aborted")
            return True

        # 先判分/取反馈，拿到结果才取消旧任务：
        # 重复上报（返回 None）或奖励态里的「再听一遍」不该打断正在排队的推进任务。
        if kind == "replay":
            fb = study.repeat()
        elif kind == "skip":
            fb = study.skip()
        elif kind == "help":
            fb = study.hint()
        else:
            fb = study.answer(text)

        if fb is None:
            return True
        self._cancel_study_task(session)
        session.last_interaction_time = time.time()
        await self._deliver_study_feedback(session, study, fb)
        return True

    async def _handle_story_text(self, session, story, text):
        """故事阶段听到的话：口令优先，其余按当前节拍分流。

        提问节拍（line）：孩子的话是**作答**，判完立刻揭晓词卡，不用干等窗口到点；
        词卡节拍（reveal）：孩子的话是**跟读**，开口就进下一幕。
        """
        kind = story.classify(text)
        changes_beat = kind in {"end", "replay", "skip", "answer"} or story.phase == story_session.PHASE_REVEAL
        if changes_beat:
            self._cancel_study_speak(session)
            await self._flush_downlink(session, wait=0)
        if kind == "end":
            await self._finish_story_stage(session, "aborted")
            return True
        if kind == "replay":
            self._cancel_study_task(session)
            await self._push_story(session, story)
            return True
        if kind == "skip":
            self._cancel_study_task(session)
            if story.next_beat() is None:
                await self._finish_story_stage(session, "completed")
            else:
                await self._push_story(session, story)
            return True

        if kind == "answer":
            self._cancel_study_task(session)
            session.last_interaction_time = time.time()
            fb = story.judge_answer(text)
            print(f"[故事] 作答「{text}」→ {story.last_result}（{fb.get('note') if fb else '-'}）")
            if story.reveal() is None:
                # 状态对不上（不太可能）：别把会话卡死，直接下一拍
                if story.next_beat() is None:
                    await self._finish_story_stage(session, "completed")
                    return True
            await self._push_story(session, story)
            return True

        if story.phase == story_session.PHASE_REVEAL:
            self._cancel_study_task(session)
            session.last_interaction_time = time.time()
            if story.next_beat() is None:
                await self._finish_story_stage(session, "completed")
            else:
                await self._push_story(session, story)
        return True

    async def _push_study_question(self, session, q=None, opening=False):
        """下发 study 场景 + 播报题目，并挂上本档超时。"""
        study = session.study_session
        if study is None or not study.active:
            return
        if q is None:
            q = study.opening() if opening else study.question()
        ui = dict(q.get("ui") or {})
        scene = ui.pop("scene", "study")
        await self._push_ui(session, scene, **{k: v for k, v in ui.items() if v is not None})
        seconds = await self._study_speak(session, q["text"])
        self._arm_study_task(
            session, study, seconds + 0.3 + self._study_timeout_sec(),
            study.generation, "timeout",
        )

    async def _deliver_study_feedback(self, session, study, fb):
        """下发判分结果：ui 场景 → study.feedback → TTS，然后安排下一步。"""
        ui = dict(fb.get("ui") or {})
        scene = ui.pop("scene", "study")
        await self._push_ui(session, scene, **{k: v for k, v in ui.items() if v is not None})

        payload = {
            "type": "study.feedback",
            "session_id": study.session_id,
            "word_id": study.word_id(),
            "result": fb["result"],
            "next_action": fb["next_action"],
            "hint_level": fb["hint_level"],
            "score": fb["score"],
            "tts_text": fb["tts_text"],
            "ui": fb["ui"],
        }
        await session.audio_queue.put(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        )

        seconds = await self._study_speak(session, fb["tts_text"])
        action = fb["next_action"]
        generation = study.generation

        if action == "end":
            self._arm_study_task(session, study, seconds + 0.3, generation, "finish")
        elif action == "confirm":
            # 奖励态停留（默认 3 秒）后再出下一题
            delay = max(float(get_settings().study_reward_show_sec), seconds + 0.3)
            self._arm_study_task(session, study, delay, generation, "advance")
        elif action == "next":
            self._arm_study_task(session, study, seconds + 1.0, generation, "advance")
        else:  # hint
            self._arm_study_task(
                session, study, seconds + 0.3 + self._study_timeout_sec(),
                generation, "timeout",
            )

    async def _finish_study(self, session, reason="completed"):
        """结算：落盘 → 奖励态 → 结束话术 → 回待机。"""
        if session.story_mode:
            # 故事阶段被设备或孩子中断：不落盘、不推奖励态，直接收尾回待机
            await self._finish_story_stage(session, reason)
            return
        study = session.study_session
        self._cancel_study_task(session)
        if study is None:
            return
        # 结算话术前先把在途播报掐断、把设备缓冲清掉，否则"好，今天学到这里"
        # 会和还没播完的题目/反馈叠在一起（无 AEC 的板子上听起来就是两个人说话）
        self._cancel_study_speak(session)
        await self._flush_downlink(session, wait=0.2)
        session.study_session = None
        # 学习期间暂停的音乐不自动续播，避免结算话术刚落就突然响起背景音乐
        session.music_resume_pending = False
        # 不让教材热词继续影响离开学习后的自由聊天。
        session.reset_asr()
        summary = study.finish(reason)
        print(f"[学习] 会话结束 {study.session_id} reason={reason} "
              f"对 {summary['correct']} 近 {summary['near']} 错 {summary['wrong']} "
              f"超时 {summary['timeout']} 星 {summary['stars']}")

        if reason != "completed":
            await self._send_study_exit(session, study.session_id)
            return

        await self._push_ui(
            session, "reward",
            stars=summary["stars"],
            taught_ok=summary["taught_ok"],
            text=summary["text"],
        )
        await self._study_speak(session, summary["text"])
        session.last_interaction_time = time.time()
        self._schedule_idle(session, delay=10.0)

    async def _send_study_exit(self, session, session_id):
        """退出先清设备答题状态，再回待机；不追加收尾语音。"""
        session.tts_guard_until = 0.0
        await session.audio_queue.put(json.dumps({
            "type": "study.feedback", "session_id": session_id,
            "result": "ended", "next_action": "end",
        }))
        await self._push_ui(session, "idle")

    async def _study_speak(self, session, text, voice=None, speech_rate=None):
        """学习场景播报：等 TTS 合成完，返回估算的音频秒数（用于安排下一步时点）。

        与 speak_short 的区别：学习会话需要精确的「播完再等 N 秒」节奏，
        所以这里同步等合成、按 PCM 字节数估算播放时长，并把估算值交给调用方。

        voice / speech_rate：故事阶段换一路音色和更慢的语速，让孩子听得出
        「讲故事的小布」和「考我的小布」不是一个语气。本地 sherpa 音色固定，会自动忽略。

        串行化：_study_speak 可能在"台词念到一半"和"退出话术"两个协程里并发进来，
        并发 feed 同一个 opus 编码器会直接变成杂音（这就是退出时两股声音的根因）。
        这里用 epoch + 锁双保险：epoch 让在途的旧播报立刻哑掉，锁避免真的同时喂数据。
        """
        if not text or not session.connected:
            return 0.0

        session.study_speak_epoch += 1
        epoch = session.study_speak_epoch
        locked = False
        try:
            await asyncio.wait_for(session.study_speak_lock.acquire(), timeout=1.5)
            locked = True
        except asyncio.TimeoutError:
            # 上一路卡在网络里：它的 epoch 已失效、不会再 feed，直接接播是安全的
            print("[学习播报] 上一路 TTS 未退出，跳过排队直接接播")
        except asyncio.CancelledError:
            raise

        loop = asyncio.get_running_loop()
        loop_thread_id = threading.get_ident()
        pcm_total = [0]

        def enqueue_pcm(pcm_bytes):
            if session.study_speak_epoch != epoch or not session.connected:
                return
            pcm_total[0] += len(pcm_bytes)
            for frame in session.opus_encoder.feed(pcm_bytes):
                session.audio_queue.put_nowait(frame)

        def tts_cb(pcm_bytes):
            # 编码器只能在事件循环线程使用；实际执行回调时再次检查epoch。
            if threading.get_ident() == loop_thread_id:
                enqueue_pcm(pcm_bytes)
            else:
                loop.call_soon_threadsafe(enqueue_pcm, pcm_bytes)

        try:
            if session.study_speak_epoch != epoch:
                return 0.0
            session.opus_encoder.reset()
            await session.audio_queue.put(XiaozhiProtocol.build_tts_state("start"))
            print(f"[小布]: {text}")
            await session.audio_queue.put(
                XiaozhiProtocol.build_tts_state("sentence_start", text)
            )
            voice_obj = session.assistant.tts_voice
            try:
                from src.parent import store as parent_store
                selected_voice = parent_store.voice_settings(session.speaker)
                voice = selected_voice.get("voice_id") or voice
            except Exception as error:
                print(f"[音色读取失败] {type(error).__name__}，沿用默认音色")
            if hasattr(voice_obj, "generate_speech_async"):
                await voice_obj.generate_speech_async(
                    text, tts_cb, session.downlink_sample_rate, voice, speech_rate,
                )
            else:
                # 本地 sherpa 音色与语速固定，不接受这两个参数
                await asyncio.to_thread(
                    voice_obj.generate_speech,
                    text, tts_cb, session.downlink_sample_rate,
                )
            await asyncio.sleep(0)  # drain callbacks posted by the blocking TTS worker
            if session.study_speak_epoch != epoch:
                return 0.0
            for frame in session.opus_encoder.flush():
                session.audio_queue.put_nowait(frame)
            await session.audio_queue.put(XiaozhiProtocol.build_tts_state("stop"))
        except Exception as e:
            print(f"[学习播报失败] {e}")
        finally:
            if locked:
                session.study_speak_lock.release()

        if session.study_speak_epoch != epoch:
            return 0.0
        seconds = pcm_total[0] / (2.0 * max(1, session.downlink_sample_rate))
        # 没有 AEC：TTS 播放期间屏蔽上行音频，防止把喇叭里的题面当成答案
        session.tts_guard_until = max(session.tts_guard_until, time.time() + seconds + 0.4)
        return seconds

    def _cancel_study_speak(self, session):
        """让在途的学习播报立刻哑掉（不阻塞等待网络线程退出）。

        退出/打断时必须先调这个，否则"正在讲的台词"会和"收尾话术"一起推流，
        设备端听到的就是两个人同时说话。
        """
        session.study_speak_epoch += 1

    async def _music_loop(self, session):
        """按真实时长节奏推送 WAV；暂停时原地等待，恢复后从断点继续。"""
        import wave as _wave

        try:
            with _wave.open(session.music_file, "rb") as wf:
                total = wf.getnframes()
                rate = wf.getframerate()
                data = wf.readframes(total)
        except Exception as e:
            print(f"[音乐读取失败] {e}")
            session.music_task = None
            return

        chunk_size = 4096
        # 4096 字节 = 2048 采样点（16bit 单声道）→ 该块对应多少秒
        chunk_seconds = (chunk_size / 2) / float(rate or 16000)

        pos = session.music_pos
        # 固件只在 kDeviceStateSpeaking 状态下才把下行音频送进解码队列
        # (application.cc: OnIncomingAudio)，所以放歌前必须让设备处于 Speaking，
        # 并且整首歌期间不能发 tts stop。
        session.audio_queue.put_nowait(XiaozhiProtocol.build_tts_state("start"))
        was_paused = False
        try:
            while pos < len(data):
                if not session.connected:
                    return
                if session.music_task is None:
                    return
                if session.music_paused:
                    # 暂停：原地等待，不推流也不占带宽；恢复后从断点续播
                    was_paused = True
                    await asyncio.sleep(0.1)
                    continue
                if was_paused:
                    # 从暂停恢复：设备可能已被 abort 打回 Listening，
                    # 而固件只在 Speaking 才播下行音频，故需要重新置为 Speaking。
                    session.audio_queue.put_nowait(XiaozhiProtocol.build_tts_state("start"))
                    was_paused = False
                chunk = data[pos:pos + chunk_size]
                pos += len(chunk)
                session.music_pos = pos
                for frame in session.opus_encoder.feed(chunk):
                    session.audio_queue.put_nowait(frame)
                await asyncio.sleep(chunk_seconds)
            print("[音乐结束] 播放完毕")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[音乐循环异常] {e}")
        finally:
            # 只有自然播完才清状态；被替换/停止时由 stop_music 负责收尾
            if pos >= len(data):
                session.music_task = None
                session.music_file = None
                session.music_pos = 0
                session.music_resume_pending = False
                try:
                    session.audio_queue.put_nowait(XiaozhiProtocol.build_tts_state("stop"))
                except Exception:
                    pass

    async def stop_music(self, session, reply_text=None, quiet=False, tts_callback=None):
        """真正停止音乐（清空队列中的音乐帧，避免"说停了还在响"）。"""
        task = session.music_task
        session.music_task = None
        session.music_paused = False
        session.music_resume_pending = False
        session.music_paused_since = 0.0
        session.music_pause_voice_seen = False
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        session.clear_queue()
        session.music_file = None
        session.music_pos = 0
        if task is not None:
            # 明确停止播放：等这轮回复说完（约 12 秒）切回待机页
            self._schedule_idle(session, delay=12.0)
        if task is not None and not quiet:
            print("\n[音乐停止] 用户明确要求停止")
            if reply_text:
                # music_task 已置 None，speak_short 会自动补 tts stop 收尾
                await self.speak_short(session, reply_text, tts_callback)

    async def handle_audio_frame(self, session, data):
        # tts_guard_until 是 speak_short 播确认语期间的屏蔽窗口：这块板没有 AEC，
        # 喇叭回灌麦克风会被 ASR 当成新指令（"好的，音量调到90"→又调一次音量）。
        if session.is_processing or time.time() < session.tts_guard_until:
            return

        # 正常放歌期间丢弃上行音频：音乐经喇叭回灌麦克风会被服务端当成指令，
        # 表现为"被自己放的音乐打断"。打断统一交给设备端唤醒词（它会发 abort）。
        # 暂停态（被打断）不丢，此时正是要听用户说话。
        if session.music_task is not None and not session.music_paused:
            return

        try:
            pcm = session.opus_decoder.decode(data, session.uplink_frame_size)
        except Exception as e:
            print(f"[Opus解码错误] Device={session.device_id} Error={e}")
            return

        if not pcm:
            return

        import numpy as np
        samples = np.frombuffer(pcm, dtype=np.int16)
        if len(samples) == 0:
            return

        session.buffer.extend(pcm)

        samples_ac = samples.astype(np.float32) - np.mean(samples)
        rms = np.sqrt(np.mean(samples_ac ** 2)) if len(samples_ac) > 0 else 0.0
        duration = len(samples) / session.uplink_sample_rate

        # rms 高门限（1200）才算"真人在说话"：音乐回灌（歌词）也能推高 rms，
        # 但通常低于这个量级。用于区分真打断与设备端唤醒词被音乐误命中。
        if rms < 300.0:
            session.silent_duration += duration
        else:
            session.silent_duration = 0.0
            if session.music_paused and rms > 1200.0:
                # 音乐暂停待续播期间用户真开口了：刷新交互计时并标记"听到人声"，
                # 避免 idle_checker 的"自动续播"抢在用户说话中途把音乐放出来。
                session.music_pause_voice_seen = True
                session.last_interaction_time = time.time()

        cutoff_len = getattr(session.assistant.settings, 'silence_cutoff_len', 1.5)

        if (session.silent_duration > 10.0 and not session.is_processing
                and session.study_session is None and session.dictation is None):
            try:
                await session.websocket.send(XiaozhiProtocol.build_listen_state("stop"))
            except Exception:
                pass
            print(f"\n[静音超时] Device={session.device_id} 已通知终端停止监听")
            session.buffer = bytearray()
            session.silent_duration = 0.0
            session.is_awake = False
            session.reset_asr()
            session.last_partial_text = ""
            return

        if session.assistant.is_cloud_asr:
            if session.cloud_asr_client is None:
                from src.websocket.asr_doubao import DoubaoASRClient
                http_session = await session.assistant.get_http_session()
                session.cloud_asr_client = DoubaoASRClient(
                    session.assistant.settings.doubao_asr_appid,
                    session.assistant.settings.doubao_asr_token,
                    session.assistant.settings.doubao_asr_cluster,
                    session.assistant.settings.doubao_asr_url,
                    session=http_session,
                    language=getattr(session.assistant.settings, 'doubao_asr_language', ''),
                    api_key=session.assistant.settings.effective_asr_api_key,
                    hotwords=session.study_hotwords(),
                )
                asyncio.create_task(session.cloud_asr_client.start())

            client = session.cloud_asr_client
            terminal_text = ""
            if client.is_running:
                client.feed_audio(pcm)
            else:
                # 终包会先令 is_running=False，但其中仍可能带有最终识别文本。
                # 必须先消费未处理的分句，不能把最后的 hello 当成断流直接丢掉。
                utterances = getattr(client, "last_utterances", [])
                processed = getattr(client, "processed_utterance_count", 0)
                terminal_text = ("".join(u.get("text", "") for u in utterances[processed:])
                                 if utterances else client.current_text).strip()
                if not terminal_text and not client.ready_sentences:
                    print("\n[ASR 断流] 识别流已结束且无剩余文本，立即重建")
                    session.reset_asr()
                    await session.prewarm_cloud_asr()
                    client = session.cloud_asr_client
            current_text = client.current_text
            if current_text:
                current_text = current_text.lower()

            is_endpoint = False
            text_to_process = ""
            if client.ready_sentences:
                text_to_process = client.ready_sentences.pop(0).lower()
                is_endpoint = True
            elif terminal_text:
                text_to_process = terminal_text.lower()
                is_endpoint = True
            else:
                flushed = client.check_and_flush_final_sentence(silence_timeout=cutoff_len)
                if flushed:
                    text_to_process = flushed.lower()
                    is_endpoint = True
                elif session.silent_duration > cutoff_len and len(current_text.strip()) > 0:
                    text_to_process = current_text
                    is_endpoint = True
        else:
            if session.asr_stream is None:
                session.asr_stream = session.assistant.create_asr_stream()
            session.assistant.feed_asr_stream(session.asr_stream, pcm, session.uplink_sample_rate)
            current_text = session.assistant.recognizer.get_result(session.asr_stream)
            if current_text:
                current_text = current_text.lower()
            text_to_process = current_text
            is_endpoint = session.assistant.recognizer.is_endpoint(session.asr_stream)
            if session.silent_duration > cutoff_len and len(current_text.strip()) > 0:
                is_endpoint = True

        if current_text and current_text.strip() != session.last_partial_text.strip():
            display_text = current_text.strip()
            if len(display_text) > 40:
                display_text = "..." + display_text[-37:]
            print(f"\r[正在听]: {display_text.ljust(45)}", end="", flush=True)
            session.last_partial_text = current_text
            # 实时把识别文本下发到设备屏幕（type=stt），实现逐字显示
            try:
                await session.websocket.send(XiaozhiProtocol.build_stt_text(display_text))
            except Exception:
                pass

        if is_endpoint:
            text_len = len(text_to_process.strip())
            is_valid_input = (text_len > 2) or (
                (session.is_awake or session.study_session is not None) and text_len > 0
            )

            if is_valid_input:
                print(f"\n检测到语句结束，提交处理: '{text_to_process.strip()}'")
                try:
                    await session.websocket.send(XiaozhiProtocol.build_stt_text(text_to_process.strip(), is_final=True))
                except Exception:
                    pass
                current_audio_data = session.buffer
                session.buffer = bytearray()
                session.silent_duration = 0.0
                session.reset_asr()
                asyncio.create_task(self.process_speech(session, text_to_process, current_audio_data))
                session.last_partial_text = ""
            else:
                if text_len > 0:
                    print(f"\n[忽略杂音]: '{text_to_process.strip()}'")
                session.buffer = bytearray()
                session.silent_duration = 0.0
                session.reset_asr()
                session.last_partial_text = ""

        if len(session.buffer) >= MAX_BYTES:
            if session.assistant.is_cloud_asr:
                current_text = session.cloud_asr_client.current_text if session.cloud_asr_client else ""
            else:
                current_text = session.assistant.recognizer.get_result(session.asr_stream) if session.asr_stream else ""

            text_len = len(current_text.strip())
            is_valid_input = (text_len > 2) or (
                (session.is_awake or session.study_session is not None) and text_len > 0
            )

            if is_valid_input:
                print("\n==================到达最长录音限制，强制提交")
                current_audio_data = session.buffer
                session.buffer = bytearray()
                session.silent_duration = 0.0
                if session.assistant.is_cloud_asr:
                    if session.cloud_asr_client:
                        text_to_process = session.cloud_asr_client.current_text
                    else:
                        text_to_process = ""
                else:
                    text_to_process = session.assistant.get_asr_result(session.asr_stream) if session.asr_stream else ""
                try:
                    await session.websocket.send(XiaozhiProtocol.build_stt_text(text_to_process.strip(), is_final=True))
                except Exception:
                    pass
                session.reset_asr()
                asyncio.create_task(self.process_speech(session, text_to_process, current_audio_data))
            else:
                if text_len > 0:
                    print(f"\n[忽略杂音]: '{current_text.strip()}'")
                session.buffer = bytearray()
                session.silent_duration = 0.0
                session.reset_asr()
            session.last_partial_text = ""

    async def process_speech(self, session, text, audio_data=None):
        if not text or not text.strip():
            return
        if session.dictation is not None:
            await session.dictation.text(text)
            session.last_interaction_time = time.time()
            return

        if audio_data and len(audio_data) > 0:
            try:
                fname = f"debug_{session.device_id.replace(':', '-')}.wav"
                with wave.open(fname, 'wb') as wf:
                    wf.setnchannels(CHANNELS)
                    wf.setsampwidth(WIDTH)
                    wf.setframerate(session.uplink_sample_rate)
                    wf.writeframes(audio_data)
            except Exception as e:
                print(f"[Debug] 保存音频失败: {e}")

        loop = asyncio.get_running_loop()
        loop_thread_id = threading.get_ident()

        def tts_callback(pcm_bytes):
            if not session.connected:
                return
            try:
                opus_frames = session.opus_encoder.feed(pcm_bytes)
                for frame in opus_frames:
                    if threading.get_ident() == loop_thread_id:
                        # 事件循环线程内同步回调 (如 TTS 缓存命中): 直接入队, 保证帧序
                        session.audio_queue.put_nowait(frame)
                    else:
                        # 工作线程回调: 线程安全调度入队
                        loop.call_soon_threadsafe(session.audio_queue.put_nowait, frame)
            except Exception as e:
                print(f"[Opus编码错误] {e}")

        # ---- 放歌被打断后的暂停期：只挡"残留余响"，不再挡真人正常回话 ----
        # 这块板没有 AEC，放歌时音乐回灌会把歌词送进 ASR。但音乐一旦暂停、队列已被
        # clear_queue 清空，喇叭就是静音的，此时麦克风里基本只有真人声音。
        # 所以这里只做两道窄保险：① 暂停后 0.8 秒内的余响直接丢；
        # ② 全程没听到 rms>1200 的人声就判为残留回灌。
        # 之前还要求"必须像指令"，导致用户正常回话被丢掉 ⇒ 体感"回话卡住"，已去掉。
        if session.music_task is not None and session.music_paused:
            # 刚暂停的头 0.8 秒内不采信：设备端 I2S/DMA 里还压着最后一点音频，
            # 这段余响会被 ASR 听成"停止播放"之类的假指令（实测把歌误停了）。
            if time.time() - session.music_paused_since < 0.8:
                print(f"\n[忽略音乐回灌] '{text.strip()}'（暂停余响期）")
                return
            if not session.music_pause_voice_seen:
                print(f"\n[忽略音乐回灌] '{text.strip()}'（暂停期未听到人声，稍后自动续播）")
                return

        # ---- 小老师学习会话：作答与口令优先走 StudySession，不走大模型 ----
        # 放在唤醒校验之前：学习期间设备持续聆听，孩子不需要每题都喊唤醒词。
        if session.study_session is not None and session.study_session.active:
            if await self._handle_study_text(session, text):
                session.last_interaction_time = time.time()
                return

        # ---- 音乐控制 / 音量控制的语音指令：本地直判，不走大模型 ----
        # 好处：零延迟、不消耗 LLM 额度（当前免费额度紧张），且行为确定可测。
        if await self.handle_voice_command(session, text, tts_callback):
            session.last_interaction_time = time.time()
            return

        if not session.is_awake:
            if re.search(WAKE_PATTERN, text):
                print(f"\n[唤醒成功] 识别到唤醒词: {text}")
                session.is_awake = True
                session.is_processing = True
                session.last_interaction_time = time.time()

                try:
                    payload = XiaozhiProtocol.build_llm_emotion(Emotion.CHAT)
                    await session.websocket.send(payload)
                except Exception:
                    pass

                async def reply_wake_word():
                    try:
                        session.opus_encoder.reset()
                        await session.audio_queue.put(XiaozhiProtocol.build_tts_state("start"))

                        reply_text = "小主人，有什么吩咐，我可以随时跟你做英语交流。请问你现在上几年级了呢？"
                        print(f"[AI]: {reply_text}")
                        await session.audio_queue.put(
                            XiaozhiProtocol.build_tts_state("sentence_start", reply_text)
                        )
                        if hasattr(session.assistant.tts_voice, 'generate_speech_async'):
                            await session.assistant.tts_voice.generate_speech_async(
                                reply_text, tts_callback, session.downlink_sample_rate
                            )
                        else:
                            await loop.run_in_executor(
                                None, session.assistant.tts_voice.generate_speech,
                                reply_text, tts_callback, session.downlink_sample_rate
                            )

                        remaining = session.opus_encoder.flush()
                        for frame in remaining:
                            session.audio_queue.put_nowait(frame)
                        await session.audio_queue.put(XiaozhiProtocol.build_tts_state("stop"))
                    except Exception as e:
                        print(f"唤醒回复错误: {e}")
                    finally:
                        while not session.audio_queue.empty() and session.connected:
                            await asyncio.sleep(0.5)
                        session.last_interaction_time = time.time()
                        session.is_processing = False
                        print("\n>>> 系统已唤醒，请直接说出指令 (30秒内无操作将自动休眠)...")

                asyncio.create_task(reply_wake_word())
                return
            else:
                print(f"\n[未唤醒] 忽略环境对话: {text}")
                return

        # ---- 语音开局：小布，背单词 / 开始背单词 ----
        if session.study_session is None and re.search(r"背单词|学单词|学个单词|学习单词|学习英语|开始学习|小老师|讲故事|听故事", text):
            print(f"\n[学习] 语音开局: '{text.strip()}'")
            await self._handle_study_start(session, {"mode": "teacher"})
            return

        session.is_processing = True

        async def run_ai():
            # 本次回答里技能带出的音乐文件。在 try 外声明，保证 finally 一定能用到
            # （异常打断时也不能因为变量未定义再炸一次）。
            music_files = []

            def on_music_file(path):
                if path:
                    music_files.append(path)

            try:
                # 新一轮对话：先清掉上一轮的"单词卡保持"状态
                session.word_card_hold = False
                if "故事" in text:
                    emotion = Emotion.STORY
                elif "歌" in text or "音乐" in text or "播放" in text:
                    emotion = Emotion.MUSIC
                else:
                    emotion = Emotion.CHAT

                # 孩子在问某个单词的意思/拼写/读音：立刻把单词卡推上屏（不打断回答）
                # word_card_hold 让这张卡在本轮回答期间不被字幕回退逻辑盖掉
                query_card = word_card.parse_word_query(text)
                if query_card:
                    session.word_card_hold = True
                    await self._push_ui(session, "word", **query_card)
                elif emotion == Emotion.STORY:
                    # 讲故事：屏幕只显示"在听故事"的表情，问题答完后回待机
                    session.media_kind = "story"
                    await self._push_ui(session, "music", kind="story", playing=True)
                else:
                    # 普通对话（含听写报词）：切对话形态，露出字幕气泡
                    await self._push_ui(session, "chat")

                try:
                    payload = XiaozhiProtocol.build_llm_emotion(emotion)
                    await session.websocket.send(payload)
                except Exception:
                    pass

                session.opus_encoder.reset()
                await session.audio_queue.put(XiaozhiProtocol.build_tts_state("start"))

                def on_sentence(sentence_text):
                    # 听写：这句话若在报单词（"第一个单词是 apple"），先把单词卡
                    # （type=ui, scene=word）入队，再下发字幕，保证卡片与语音同步。
                    card, total = word_card.parse_sentence(sentence_text)
                    if total:
                        session.dictation_total = total
                    # 背单词讲解（"apple，意思是苹果"）没有"第 N 个单词"的格式，
                    # 单独识别一次，同样把单词 + 中文推上屏并保持整轮回答
                    teach = None if card else word_card.parse_teaching(sentence_text)
                    if card:
                        if DICTATION_SHOW_WORD or session.word_card_hold:
                            # 要么要求直接显示，要么就是提问场景：直接整卡上屏
                            self._push_ui_threadsafe(
                                session, loop, "word",
                                word=card["word"],
                                trans=card["trans"],
                                sentence=card["sentence"],
                                index=card.get("index", 0),
                                total=session.dictation_total or 0,
                            )
                        else:
                            # 听写报词（不显示）：只出进度条，卡片中间显示"听写中…"
                            self._push_ui_threadsafe(
                                session, loop, "word",
                                word="",
                                trans="",
                                sentence="",
                                index=card.get("index", 0),
                                total=session.dictation_total or 0,
                            )
                    elif teach:
                        # 讲解句：整卡上屏（图片/中文/例句），并让卡片留在本轮回答期间
                        session.word_card_hold = True
                        self._push_ui_threadsafe(
                            session, loop, "word",
                            word=teach["word"],
                            trans=teach["trans"],
                            sentence=teach["sentence"],
                            index=0,
                            total=0,
                        )
                    elif session.ui_scene == "word" and not session.word_card_hold:
                        # 单词卡场景里出现非报词句子（如"听写结束"）：回到普通聊天画面
                        self._push_ui_threadsafe(session, loop, "chat")
                    # 逐句把 AI 回复文本下发到设备屏幕（type=tts, state=sentence_start）。
                    # 用 call_soon_threadsafe 保证该文本先于对应音频帧入队。
                    loop.call_soon_threadsafe(
                        session.audio_queue.put_nowait,
                        XiaozhiProtocol.build_tts_state("sentence_start", sentence_text)
                    )

                await loop.run_in_executor(
                    None, session.assistant.process_text,
                    text, tts_callback, session.downlink_sample_rate, session.chat_agent,
                    on_sentence, on_music_file
                )

                remaining = session.opus_encoder.flush()
                for frame in remaining:
                    session.audio_queue.put_nowait(frame)
                # 本轮要放歌时不发 tts stop：固件只在 Speaking 才把下行音频入队，
                # 发了 stop 会掉回 Listening，音乐帧会被整段丢弃（听感：没声音）。
                # 状态交给 start_music 的 _music_loop 保持。
                if not music_files:
                    await session.audio_queue.put(XiaozhiProtocol.build_tts_state("stop"))
            except Exception as e:
                print(f"run_ai 错误: {e}")
            finally:
                while not session.audio_queue.empty() and session.connected:
                    await asyncio.sleep(0.5)
                if session.connected:
                    await asyncio.sleep(1.0)
                session.last_interaction_time = time.time()
                if session.connected and music_files:
                    # 点歌：等这轮回答（含"好的，正在为您播放…"）播完再开播
                    session.music_resume_pending = False
                    await self.start_music(session, music_files[0])
                elif session.music_task is not None and session.music_paused:
                    # 之前放歌被打断：这一轮答复完毕，从暂停处自动续播
                    self._resume_music(session, "回答完毕，自动继续播放")
                else:
                    # 闲着没事：字幕保留 10 秒后切回待机页（天气/励志语/闹钟）
                    self._schedule_idle(session, delay=10.0)
                session.is_processing = False
                print("\n>>> 回答完毕。您可以继续提问 (30秒内无操作将自动休眠)...")

        asyncio.create_task(run_ai())

    async def play_audio_queue(self, session):
        start_time = time.time()
        audio_time_sent = 0.0

        while True:
            try:
                chunk = await session.audio_queue.get()
                if not session.connected:
                    start_time = time.time()
                    audio_time_sent = 0.0
                    continue

                if isinstance(chunk, bytes):
                    await session.websocket.send(chunk)
                    audio_time_sent += session.downlink_frame_ms / 1000.0
                elif isinstance(chunk, str):
                    # 早已排队的待机消息也不能在开课后发出，避免队列积压造成闪屏。
                    if session.study_session is not None or session.dictation is not None or session.pairing_until > time.time():
                        try:
                            payload = json.loads(chunk)
                            if payload.get("type") == "ui" and payload.get("scene") == "idle":
                                continue
                        except (ValueError, AttributeError):
                            pass
                    await session.websocket.send(chunk)

                elapsed = time.time() - start_time
                if audio_time_sent > elapsed + 0.3:
                    await asyncio.sleep(audio_time_sent - elapsed - 0.3)
                elif elapsed > audio_time_sent + 1.0:
                    start_time = time.time()
                    audio_time_sent = 0.0

            except websockets.exceptions.ConnectionClosed:
                session.connected = False
            except asyncio.CancelledError:
                break
            except Exception:
                session.connected = False

    async def idle_checker(self, session):
        while True:
            await asyncio.sleep(1)
            if not session.connected:
                continue

            if (session.study_session is not None or session.dictation is not None
                    or session.pairing_until > time.time()):
                # 学习引擎负责提示与超时；普通聊天的 30 秒休眠不能终止答题监听。
                continue

            # 正在放歌：持续刷新交互计时。否则 30 秒一到会被判成空闲，
            # 给设备发 listen stop，正在放的歌会被掐掉。
            if session.music_task is not None and not session.music_paused:
                session.last_interaction_time = time.time()
                continue

            # 被打断挂着"待续播"但一直没人说话（多半是音乐回灌导致的误唤醒）：
            # 区分两种情况决定等待时长——
            #   暂停后一秒人声都没听到 → 误唤醒，2.5 秒就悄悄续播，用户几乎无感；
            #   听到了人声            → 真打断，等用户把话说完（6 秒静默）再续播。
            # 人声由 handle_audio_frame 里 rms 门限检测并刷新 last_interaction_time。
            if (session.music_task is not None and session.music_paused
                    and session.music_resume_pending and not session.is_processing
                    and session.study_session is None):
                if session.music_pause_voice_seen:
                    waited = time.time() - session.last_interaction_time
                    limit = 6.0
                else:
                    waited = time.time() - session.music_paused_since
                    limit = 2.5
                if waited > limit:
                    self._resume_music(
                        session,
                        "无后续对话，自动继续播放" if session.music_pause_voice_seen else "误唤醒，自动继续播放",
                    )
                continue

            if session.is_awake and not session.is_processing:
                if time.time() - session.last_interaction_time > 30:
                    session.is_awake = False
                    print(f"\n>>> Device={session.device_id} 30秒内无语音输入，系统已自动切入待机模式...")
                    try:
                        payload = XiaozhiProtocol.build_llm_emotion(Emotion.IDLE)
                        await session.websocket.send(payload)
                        await session.websocket.send(XiaozhiProtocol.build_listen_state("stop"))
                    except Exception:
                        pass


async def main():
    settings = get_settings()
    server = AudioServer()
    # 家长端 HTTP 接口需要查在线设备/下发音量：把语音运行时暴露给 src.parent.runtime
    try:
        from src.parent import runtime as parent_runtime
        parent_runtime.bind(server, asyncio.get_running_loop())
    except Exception as e:
        print(f"[家长端] 运行时桥接失败（不影响语音）: {e}")
    host = settings.ws_host
    port = settings.ws_port
    print(f"正在启动 WebSocket 服务器 ({host}:{port})...")

    # 同进程拉起对外 HTTP 接口层（8111）：设备开机 OTA 取配置/版本检查 + 小程序数据面。
    # HTTP 起不来不影响语音主链路，故单独兜底。
    try:
        from src.api.app import start_http_server
        asyncio.create_task(start_http_server())
        print(f"正在启动 HTTP 接口层 (端口 {settings.api_port})...")
    except Exception as e:
        print(f"[HTTP] 接口层启动失败（不影响语音服务）: {e}")

    async with websockets.serve(server._guarded, host, port, max_size=10*1024*1024):
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
