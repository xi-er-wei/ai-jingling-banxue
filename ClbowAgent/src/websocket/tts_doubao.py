import asyncio
import json
import logging
import uuid
import struct
import traceback
import aiohttp

from src.core.config import get_settings

logger = logging.getLogger(__name__)

# --- 自定义协议解析 ---
class MsgType:
    FullClientRequest = 1
    FullServerResponse = 9
    AudioOnlyServer = 11
    Error = 15

class EventType:
    SessionFinished = "SessionFinished"

class DoubaoTTS:
    """
    对接火山引擎（豆包）V3 WebSocket TTS 接口。
    将文字转换为 16kHz PCM 16-bit 格式。
    使用 aiohttp 替代 websockets 以避免版本兼容性 bug 并增强连接稳定性。
    """
    def __init__(self):
        self.settings = get_settings()
        if not self.settings.doubao_tts_api_key and not (
                self.settings.doubao_tts_appid and self.settings.doubao_tts_access_token):
            raise ValueError("请配置 DOUBAO_TTS_API_KEY，或 DOUBAO_TTS_APPID 与 DOUBAO_TTS_ACCESS_TOKEN。")
            
        print("[DoubaoTTS] 正在初始化火山引擎云端 V3 TTS 客户端...")
        self.tts_ready = True
        try:
            self.loop = asyncio.get_event_loop()
        except RuntimeError:
            self.loop = None

    def request_headers(self):
        headers = {
            "X-Api-Resource-Id": self.settings.doubao_tts_resource_id,
            "X-Api-Connect-Id": str(uuid.uuid4()),
            "X-Control-Require-Usage-Tokens-Return": "*",
        }
        if self.settings.doubao_tts_api_key:
            headers["X-Api-Key"] = self.settings.doubao_tts_api_key
        else:
            headers["X-Api-App-Id"] = self.settings.doubao_tts_appid
            headers["X-Api-Access-Key"] = self.settings.doubao_tts_access_token
        return headers
        
    def generate_speech(self, text: str, callback=None, sample_rate=16000,
                        voice: str = None, speech_rate: int = None):
        """阻塞版合成；voice / speech_rate 留空则用配置里的默认值。

        这两个参数让调用方按场景换音色（讲故事 vs 考单词），
        音色不存在时 generate_speech_async 会自动回退到默认音色，不会整段没声音。
        """
        if not text.strip():
            return
            
        if self.loop and self.loop.is_running():
            future = asyncio.run_coroutine_threadsafe(
                self.generate_speech_async(text, callback, sample_rate, voice, speech_rate),
                self.loop
            )
            try:
                future.result()
            except Exception as e:
                print(f"\n[DoubaoTTS Error] 火山引擎语音合成失败: {e}")
                traceback.print_exc()
        else:
            try:
                asyncio.run(self.generate_speech_async(text, callback, sample_rate, voice, speech_rate))
            except Exception as e:
                print(f"\n[DoubaoTTS Error] 火山引擎语音合成失败: {e}")
                traceback.print_exc()

    async def generate_speech_async(self, text: str, callback, sample_rate,
                                    voice: str = None, speech_rate: int = None):
        import hashlib
        import os

        speaker = (voice or self.settings.doubao_tts_voice or "").strip()
        rate = int(speech_rate) if speech_rate is not None else 0
        
        # 计算文本、采样率、音色、语速的 MD5 哈希作为缓存文件名
        # 语速必须进 key：同一句话用不同语速合成，缓存混用会让"讲慢一点"失效
        hash_input = f"{text}_{sample_rate}_{speaker}_{rate}".encode('utf-8')
        text_hash = hashlib.md5(hash_input).hexdigest()
        cache_dir = os.path.join(os.path.dirname(__file__), "tts_cache")
        os.makedirs(cache_dir, exist_ok=True)
        cache_file = os.path.join(cache_dir, f"{text_hash}.pcm")
        
        # 如果缓存文件存在，直接读取播放，不请求云端，实现零延迟响应
        if os.path.exists(cache_file):
            print(f"[DoubaoTTS] 命中本地 TTS 缓存: '{text}' -> {cache_file}，直接播放...")
            try:
                with open(cache_file, "rb") as f:
                    chunk_size = 4096
                    while True:
                        chunk = f.read(chunk_size)
                        if not chunk:
                            break
                        if callback:
                            callback(chunk)
                return
            except Exception as e:
                print(f"[DoubaoTTS] 读取缓存失败: {e}，将重新调用 API 合成...")

        headers = self.request_headers()

        body = {
            "req_params": {
                "speaker": speaker,
                "text": text,
                "audio_params": {
                    "format": "pcm",
                    "sample_rate": sample_rate,
                }
            }
        }
        # 只有显式给了语速才带这个字段：默认不带，避免不同音色对参数支持不一致时整段失败
        if rate:
            body["req_params"]["audio_params"]["speech_rate"] = rate

        url = self.settings.doubao_tts_url
        
        max_retries = 3
        for attempt in range(max_retries):
            try:
                # 优先代理直连尝试，失败后转为直连(trust_env=False)避开本地代理软件(如 Clash)分流拦截导致的 SSL 握手重置
                use_proxy = (attempt == 0)
                proxy = None
                if use_proxy:
                    import urllib.request
                    proxies = urllib.request.getproxies()
                    proxy = proxies.get('https') or proxies.get('http')
                
                async with aiohttp.ClientSession(trust_env=use_proxy) as session:
                    # 设定 timeout=1.5 防止代理连接被挂起导致长时间等待响应
                    async with session.ws_connect(url, headers=headers, proxy=proxy, timeout=1.5) as ws:
                        # 构造并发起客户端请求
                        header = bytearray([0x11, 0x10, 0x10, 0x00])
                        payload = json.dumps(body).encode('utf-8')
                        size = struct.pack(">I", len(payload))
                        await ws.send_bytes(header + size + payload)
                        print(f"[DoubaoTTS] 请求已发送，等待服务器响应...")

                        accumulated_audio = bytearray()
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.BINARY:
                                res = msg.data
                                if len(res) < 4:
                                    continue
                                header_bytes = res[:4]
                                msg_type = (header_bytes[1] & 0xf0) >> 4
                                payload_bytes = res[4:] 
                                
                                event = None
                                if msg_type == MsgType.FullServerResponse:
                                    try:
                                        json_start = payload_bytes.find(b'{')
                                        if json_start != -1:
                                            data_str = payload_bytes[json_start:].decode('utf-8')
                                            print(f"[DoubaoTTS] FullServerResponse JSON: {data_str}")
                                            data = json.loads(data_str)
                                            if "usage" in data or data.get("sequence", 0) < 0 or data.get("code") == 1000:
                                                event = EventType.SessionFinished
                                    except Exception as e:
                                        print(f"[DoubaoTTS] JSON parse error: {e}")

                                elif msg_type == MsgType.AudioOnlyServer:
                                    try:
                                        reqlen = struct.unpack(">I", payload_bytes[4:8])[0]
                                        audio_size_offset = 8 + reqlen
                                        audio_size = struct.unpack(">I", payload_bytes[audio_size_offset:audio_size_offset+4])[0]
                                        audio_data_offset = audio_size_offset + 4
                                        payload_bytes = payload_bytes[audio_data_offset:audio_data_offset+audio_size]
                                    except Exception as e:
                                        print(f"[DoubaoTTS] Audio payload extract warning: {e}")

                                if msg_type == MsgType.Error:
                                    err_msg = payload_bytes.decode('utf-8', errors='ignore')
                                    print(f"[DoubaoTTS] Server Error Payload: {err_msg}")
                                    raise RuntimeError(f"TTS conversion failed: {err_msg}")

                                if event == EventType.SessionFinished:
                                    print("[DoubaoTTS] 收到 SessionFinished 标志，会话结束。")
                                    break
                                
                                if msg_type == MsgType.AudioOnlyServer and payload_bytes:
                                    accumulated_audio.extend(payload_bytes)
                                    if callback:
                                        callback(payload_bytes)
                                        
                            elif msg.type == aiohttp.WSMsgType.CLOSED:
                                print("[DoubaoTTS] WebSocket 连接已关闭，结束接收。\n")
                                break
                            elif msg.type == aiohttp.WSMsgType.ERROR:
                                raise RuntimeError(f"WS error: {msg.data}")
                        
                        # 成功接收到完整的合成语音后，存入本地缓存文件
                        if accumulated_audio:
                            try:
                                with open(cache_file, "wb") as f:
                                    f.write(accumulated_audio)
                                print(f"[DoubaoTTS] 已成功将合成语音存入本地缓存: {cache_file}")
                            except Exception as cache_err:
                                print(f"[DoubaoTTS] 保存缓存文件失败: {cache_err}")
                
                # 成功完成一次完整的生成流程，跳出重试循环
                break
                
            except Exception as e:
                print(f"[DoubaoTTS Error] 网络连接异常 (第 {attempt+1}/{max_retries} 次): {e}")
                err_str = str(e).lower()
                import os
                if "ANTIGRAVITY_AGENT" in os.environ and url.startswith("wss://") and any(x in err_str for x in ["ssl", "eof", "connection", "reset", "connector"]):
                    print("[DoubaoTTS] 本地沙箱环境检测：自动降级为 WS (不使用 SSL)...")
                    url = url.replace("wss://", "ws://", 1)
                if attempt < max_retries - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))  # 指数退避重试
                else:
                    # 换过音色（故事音色）却整段失败：最可能是音色 ID 不存在/未开通，
                    # 回退默认音色再合成一次。宁可声音不好听，也不能让孩子听不到故事。
                    default_voice = (self.settings.doubao_tts_voice or "").strip()
                    if speaker and default_voice and speaker != default_voice:
                        print(f"[DoubaoTTS] 音色 {speaker} 合成失败，回退默认音色 {default_voice}")
                        await self.generate_speech_async(text, callback, sample_rate, default_voice, rate)
                        return
                    raise e
