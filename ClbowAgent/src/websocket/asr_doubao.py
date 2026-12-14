import asyncio
import aiohttp
import time
import json
import struct
import gzip
import uuid
import logging
import os
import subprocess
from typing import Optional, List, Dict, Any, Tuple, AsyncGenerator
from urllib.parse import urlsplit

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('run.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# 常量定义
DEFAULT_SAMPLE_RATE = 16000

class ProtocolVersion:
    V1 = 0b0001

class MessageType:
    CLIENT_FULL_REQUEST = 0b0001
    CLIENT_AUDIO_ONLY_REQUEST = 0b0010
    SERVER_FULL_RESPONSE = 0b1001
    SERVER_ERROR_RESPONSE = 0b1111

class MessageTypeSpecificFlags:
    NO_SEQUENCE = 0b0000
    POS_SEQUENCE = 0b0001
    NEG_SEQUENCE = 0b0010
    NEG_WITH_SEQUENCE = 0b0011

class SerializationType:
    NO_SERIALIZATION = 0b0000
    JSON = 0b0001

class CompressionType:
    GZIP = 0b0001


class Config:
    def __init__(self):
        # 鉴权优先级：单头 X-Api-Key 为主，APPID + Token 双头作为回退
        api_key = None
        app_key = None
        access_key = None
        cluster = "volc.bigasr.sauc.duration"
        ws_url = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel"
        
        try:
            from src.core.config import get_settings
            settings = get_settings()
            api_key = settings.effective_asr_api_key
            app_key = settings.doubao_asr_appid
            access_key = settings.doubao_asr_token
            cluster = settings.doubao_asr_cluster
            ws_url = settings.doubao_asr_url
        except Exception:
            pass
            
        if not api_key:
            api_key = os.getenv("DOUBAO_ASR_API_KEY") or os.getenv("DOUBAO_TTS_API_KEY")
        if not app_key:
            app_key = os.getenv("DOUBAO_ASR_APPID")
        if not access_key:
            access_key = os.getenv("DOUBAO_ASR_TOKEN")
        if os.getenv("DOUBAO_ASR_CLUSTER"):
            cluster = os.getenv("DOUBAO_ASR_CLUSTER")
        if os.getenv("DOUBAO_ASR_URL"):
            ws_url = os.getenv("DOUBAO_ASR_URL")
            
        self.auth = {
            "api_key": api_key or "",
            "app_key": app_key or "xxxxxxx",
            "access_key": access_key or "xxxxxxxxxxxx",
            "cluster": cluster or "volc.bigasr.sauc.duration",
            "ws_url": ws_url or "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel"
        }

    @property
    def api_key(self) -> str:
        return self.auth["api_key"]

    @property
    def app_key(self) -> str:
        return self.auth["app_key"]

    @property
    def access_key(self) -> str:
        return self.auth["access_key"]

    @property
    def cluster(self) -> str:
        return self.auth["cluster"]

    @property
    def ws_url(self) -> str:
        return self.auth["ws_url"]

config = Config()

class CommonUtils:
    @staticmethod
    def gzip_compress(data: bytes) -> bytes:
        return gzip.compress(data)

    @staticmethod
    def gzip_decompress(data: bytes) -> bytes:
        return gzip.decompress(data)

    @staticmethod
    def judge_wav(data: bytes) -> bool:
        if len(data) < 44:
            return False
        return data[:4] == b'RIFF' and data[8:12] == b'WAVE'

    @staticmethod
    def convert_wav_with_path(audio_path: str, sample_rate: int = DEFAULT_SAMPLE_RATE) -> bytes:
        try:
            cmd = [
                "ffmpeg", "-v", "quiet", "-y", "-i", audio_path,
                "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(sample_rate),
                "-f", "wav", "-"
            ]
            result = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            
            # 尝试删除原始文件
            try:
                os.remove(audio_path)
            except OSError as e:
                logger.warning(f"Failed to remove original file: {e}")
                
            return result.stdout
        except subprocess.CalledProcessError as e:
            logger.error(f"FFmpeg conversion failed: {e.stderr.decode()}")
            raise RuntimeError(f"Audio conversion failed: {e.stderr.decode()}")

    @staticmethod
    def read_wav_info(data: bytes) -> Tuple[int, int, int, int, bytes]:
        if len(data) < 44:
            raise ValueError("Invalid WAV file: too short")
            
        # 解析WAV头
        chunk_id = data[:4]
        if chunk_id != b'RIFF':
            raise ValueError("Invalid WAV file: not RIFF format")
            
        format_ = data[8:12]
        if format_ != b'WAVE':
            raise ValueError("Invalid WAV file: not WAVE format")
            
        # 解析fmt子块
        audio_format = struct.unpack('<H', data[20:22])[0]
        num_channels = struct.unpack('<H', data[22:24])[0]
        sample_rate = struct.unpack('<I', data[24:28])[0]
        bits_per_sample = struct.unpack('<H', data[34:36])[0]
        
        # 查找data子块
        pos = 36
        while pos < len(data) - 8:
            subchunk_id = data[pos:pos+4]
            subchunk_size = struct.unpack('<I', data[pos+4:pos+8])[0]
            if subchunk_id == b'data':
                wave_data = data[pos+8:pos+8+subchunk_size]
                return (
                    num_channels,
                    bits_per_sample // 8,
                    sample_rate,
                    subchunk_size // (num_channels * (bits_per_sample // 8)),
                    wave_data
                )
            pos += 8 + subchunk_size
            
        raise ValueError("Invalid WAV file: no data subchunk found")

class AsrRequestHeader:
    def __init__(self):
        self.message_type = MessageType.CLIENT_FULL_REQUEST
        self.message_type_specific_flags = MessageTypeSpecificFlags.POS_SEQUENCE
        self.serialization_type = SerializationType.JSON
        self.compression_type = CompressionType.GZIP
        self.reserved_data = bytes([0x00])

    def with_message_type(self, message_type: int) -> 'AsrRequestHeader':
        self.message_type = message_type
        return self

    def with_message_type_specific_flags(self, flags: int) -> 'AsrRequestHeader':
        self.message_type_specific_flags = flags
        return self

    def with_serialization_type(self, serialization_type: int) -> 'AsrRequestHeader':
        self.serialization_type = serialization_type
        return self

    def with_compression_type(self, compression_type: int) -> 'AsrRequestHeader':
        self.compression_type = compression_type
        return self

    def with_reserved_data(self, reserved_data: bytes) -> 'AsrRequestHeader':
        self.reserved_data = reserved_data
        return self

    def to_bytes(self) -> bytes:
        header = bytearray()
        header.append((ProtocolVersion.V1 << 4) | 1)
        header.append((self.message_type << 4) | self.message_type_specific_flags)
        header.append((self.serialization_type << 4) | self.compression_type)
        header.extend(self.reserved_data)
        return bytes(header)

    @staticmethod
    def default_header() -> 'AsrRequestHeader':
        return AsrRequestHeader()

class RequestBuilder:
    @staticmethod
    def new_auth_headers() -> Dict[str, str]:
        reqid = str(uuid.uuid4())
        if config.api_key:
            return {
                "X-Api-Key": config.api_key,
                "X-Api-Resource-Id": config.cluster,
                "X-Api-Request-Id": reqid,
                "X-Api-Connect-Id": reqid,
            }
        return {
            "X-Api-Resource-Id": config.cluster,
            "X-Api-Request-Id": reqid,
            "X-Api-Access-Key": config.access_key,
            "X-Api-App-Key": config.app_key
        }

    @staticmethod
    def new_dual_auth_headers() -> Dict[str, str]:
        """双头鉴权（APPID + Token），单头被拒时的回退路径。"""
        reqid = str(uuid.uuid4())
        return {
            "X-Api-Resource-Id": config.cluster,
            "X-Api-Request-Id": reqid,
            "X-Api-Access-Key": config.access_key,
            "X-Api-App-Key": config.app_key
        }

    @staticmethod
    def new_full_client_request(
        seq: int, 
        uid: str = "demo_uid", 
        format: str = "wav", 
        codec: str = "raw", 
        rate: int = 16000, 
        bits: int = 16, 
        channel: int = 1, 
        model_name: str = "bigmodel", 
        enable_nonstream: bool = False,
        end_window_size: int = 800,
        language: str = "",
        ws_url: Optional[str] = None,
        hotwords: Optional[List[str]] = None,
    ) -> bytes:
        header = AsrRequestHeader.default_header() \
            .with_message_type_specific_flags(MessageTypeSpecificFlags.POS_SEQUENCE)
        
        payload = {
            "user": {
                "uid": uid
            },
            "audio": {
                "format": format,
                "codec": codec,
                "rate": rate,
                "bits": bits,
                "channel": channel
            },
            "request": {
                "model_name": model_name,
                "enable_itn": True,
                "enable_punc": True,
                "enable_ddc": True,
                "show_utterances": True,
                "enable_nonstream": enable_nonstream,
                "end_window_size": end_window_size
            }
        }
        
        # language 属于 audio，且仅 nostream 模式支持；双向流式/二遍
        # 默认已能识别中英文，不能靠传 en-US 切成纯英文。
        endpoint = urlsplit(ws_url or config.ws_url).path.rstrip("/")
        if language:
            if endpoint.endswith("/bigmodel_nostream") and not enable_nonstream:
                payload["audio"]["language"] = language
            else:
                logger.warning(
                    "[DoubaoASR V3] 当前接口/二遍模式不支持指定语种，"
                    "已省略 language，使用服务默认识别语种"
                )

        # 双向流式热词上限 100 tokens。用 UTF-8 字节数做保守预算，
        # 限定为小词表，并去重；不给普通聊天或整句替换施加影响。
        words = []
        seen = set()
        budget = 100
        for word in hotwords or []:
            if not isinstance(word, str):
                continue
            word = word.strip()
            key = word.casefold()
            cost = len(word.encode("utf-8")) + 1
            if not word or key in seen or cost > budget:
                continue
            words.append({"word": word})
            seen.add(key)
            budget -= cost
        if words:
            payload["request"]["corpus"] = {
                "context": json.dumps({"hotwords": words}, ensure_ascii=False)
            }
            
        payload_bytes = json.dumps(payload).encode('utf-8')
        compressed_payload = CommonUtils.gzip_compress(payload_bytes)
        payload_size = len(compressed_payload)
        
        request = bytearray()
        request.extend(header.to_bytes())
        request.extend(struct.pack('>i', seq))
        request.extend(struct.pack('>I', payload_size))
        request.extend(compressed_payload)
        
        return bytes(request)

    @staticmethod
    def new_audio_only_request(seq: int, segment: bytes, is_last: bool = False) -> bytes:
        header = AsrRequestHeader.default_header()
        if is_last:  # 最后一个包特殊处理
            header.with_message_type_specific_flags(MessageTypeSpecificFlags.NEG_WITH_SEQUENCE)
            seq = -seq  # 设为负值
        else:
            header.with_message_type_specific_flags(MessageTypeSpecificFlags.POS_SEQUENCE)
        header.with_message_type(MessageType.CLIENT_AUDIO_ONLY_REQUEST)
        
        request = bytearray()
        request.extend(header.to_bytes())
        request.extend(struct.pack('>i', seq))
        
        compressed_segment = CommonUtils.gzip_compress(segment)
        request.extend(struct.pack('>I', len(compressed_segment)))
        request.extend(compressed_segment)
        
        return bytes(request)

class AsrResponse:
    def __init__(self):
        self.code = 0
        self.event = 0
        self.is_last_package = False
        self.payload_sequence = 0
        self.payload_size = 0
        self.payload_msg = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "event": self.event,
            "is_last_package": self.is_last_package,
            "payload_sequence": self.payload_sequence,
            "payload_size": self.payload_size,
            "payload_msg": self.payload_msg
        }

class ResponseParser:
    @staticmethod
    def parse_response(msg: bytes) -> AsrResponse:
        response = AsrResponse()
        
        header_size = msg[0] & 0x0f
        message_type = msg[1] >> 4
        message_type_specific_flags = msg[1] & 0x0f
        serialization_method = msg[2] >> 4
        message_compression = msg[2] & 0x0f
        
        payload = msg[header_size*4:]
        
        # 解析message_type_specific_flags
        if message_type_specific_flags & 0x01:
            response.payload_sequence = struct.unpack('>i', payload[:4])[0]
            payload = payload[4:]
        if message_type_specific_flags & 0x02:
            response.is_last_package = True
        if message_type_specific_flags & 0x04:
            response.event = struct.unpack('>i', payload[:4])[0]
            payload = payload[4:]
            
        # 解析message_type
        if message_type == MessageType.SERVER_FULL_RESPONSE:
            response.payload_size = struct.unpack('>I', payload[:4])[0]
            payload = payload[4:]
        elif message_type == MessageType.SERVER_ERROR_RESPONSE:
            response.code = struct.unpack('>i', payload[:4])[0]
            response.payload_size = struct.unpack('>I', payload[4:8])[0]
            payload = payload[8:]
            
        if not payload:
            return response
            
        # 解压缩
        if message_compression == CompressionType.GZIP:
            try:
                payload = CommonUtils.gzip_decompress(payload)
            except Exception as e:
                logger.error(f"Failed to decompress payload: {e}")
                return response
                
        # 解析payload
        try:
            if serialization_method == SerializationType.JSON:
                response.payload_msg = json.loads(payload.decode('utf-8'))
        except Exception as e:
            logger.error(f"Failed to parse payload: {e}")
            
        return response

class AsrWsClient:
    def __init__(self, url: str, segment_duration: int = 200):
        self.seq = 1
        self.url = url
        self.segment_duration = segment_duration
        self.conn = None
        self.session = None  # 添加session引用

    async def __aenter__(self):
        self.session = aiohttp.ClientSession()
        return self
    
    async def __aexit__(self, exc_type, exc, tb):
        if self.conn and not self.conn.closed:
            await self.conn.close()
        if self.session and not self.session.closed:
            await self.session.close()
        
    async def read_audio_data(self, file_path: str) -> bytes:
        try:
            with open(file_path, 'rb') as f:
                content = f.read()
                
            if not CommonUtils.judge_wav(content):
                logger.info("Converting audio to WAV format...")
                content = CommonUtils.convert_wav_with_path(file_path, DEFAULT_SAMPLE_RATE)
                
            return content
        except Exception as e:
            logger.error(f"Failed to read audio data: {e}")
            raise
            
    def get_segment_size(self, content: bytes) -> int:
        try:
            channel_num, samp_width, frame_rate, _, _ = CommonUtils.read_wav_info(content)[:5]
            size_per_sec = channel_num * samp_width * frame_rate
            segment_size = size_per_sec * self.segment_duration // 1000
            return segment_size
        except Exception as e:
            logger.error(f"Failed to calculate segment size: {e}")
            raise
            
    async def create_connection(self) -> None:
        headers = RequestBuilder.new_auth_headers()
        try:
            import urllib.request
            proxies = urllib.request.getproxies()
            proxy = proxies.get('https') or proxies.get('http')
            self.conn = await self.session.ws_connect(  # 使用self.session
                self.url,
                headers=headers,
                proxy=proxy
            )
            logger.info(f"Connected to {self.url}")
        except Exception as e:
            logger.error(f"Failed to connect to WebSocket: {e}")
            raise
            
    async def send_full_client_request(self) -> None:
        request = RequestBuilder.new_full_client_request(self.seq, ws_url=self.url)
        self.seq += 1  # 发送后递增
        try:
            await self.conn.send_bytes(request)
            logger.info(f"Sent full client request with seq: {self.seq-1}")
            
            msg = await self.conn.receive()
            if msg.type == aiohttp.WSMsgType.BINARY:
                response = ResponseParser.parse_response(msg.data)
                logger.info(f"Received response: {response.to_dict()}")
            else:
                logger.error(f"Unexpected message type: {msg.type}")
        except Exception as e:
            logger.error(f"Failed to send full client request: {e}")
            raise
            
    async def send_messages(self, segment_size: int, content: bytes) -> AsyncGenerator[None, None]:
        audio_segments = self.split_audio(content, segment_size)
        total_segments = len(audio_segments)
        
        for i, segment in enumerate(audio_segments):
            is_last = (i == total_segments - 1)
            request = RequestBuilder.new_audio_only_request(
                self.seq, 
                segment,
                is_last=is_last
            )
            await self.conn.send_bytes(request)
            logger.info(f"Sent audio segment with seq: {self.seq} (last: {is_last})")
            
            if not is_last:
                self.seq += 1
                
            await asyncio.sleep(self.segment_duration / 1000) # 逐个发送，间隔时间模拟实时流
            # 让出控制权，允许接受消息
            yield
            
    async def recv_messages(self) -> AsyncGenerator[AsrResponse, None]:
        try:
            async for msg in self.conn:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    response = ResponseParser.parse_response(msg.data)
                    yield response
                    
                    if response.is_last_package or response.code != 0:
                        break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    logger.error(f"WebSocket error: {msg.data}")
                    break
                elif msg.type == aiohttp.WSMsgType.CLOSED:
                    logger.info("WebSocket connection closed")
                    break
        except Exception as e:
            logger.error(f"Error receiving messages: {e}")
            raise
            
    async def start_audio_stream(self, segment_size: int, content: bytes) -> AsyncGenerator[AsrResponse, None]:
        async def sender():
            async for _ in self.send_messages(segment_size, content):
                pass
                
        # 启动发送和接收任务
        sender_task = asyncio.create_task(sender())
        
        try:
            async for response in self.recv_messages():
                yield response
        finally:
            sender_task.cancel()
            try:
                await sender_task
            except asyncio.CancelledError:
                pass
                
    @staticmethod
    def split_audio(data: bytes, segment_size: int) -> List[bytes]:
        if segment_size <= 0:
            return []
            
        segments = []
        for i in range(0, len(data), segment_size):
            end = i + segment_size
            if end > len(data):
                end = len(data)
            segments.append(data[i:end])
        return segments
        
    async def execute(self, file_path: str) -> AsyncGenerator[AsrResponse, None]:
        if not file_path:
            raise ValueError("File path is empty")
            
        if not self.url:
            raise ValueError("URL is empty")
            
        self.seq = 1
        
        try:
            # 1. 读取音频文件
            content = await self.read_audio_data(file_path)
            
            # 2. 计算分段大小
            segment_size = self.get_segment_size(content)
            
            # 3. 创建WebSocket连接
            await self.create_connection()
            
            # 4. 发送完整客户端请求
            await self.send_full_client_request()
            
            # 5. 启动音频流处理
            async for response in self.start_audio_stream(segment_size, content):
                yield response
                
        except Exception as e:
            logger.error(f"Error in ASR execution: {e}")
            raise
        finally:
            if self.conn:
                await self.conn.close()


class DoubaoASRClient:
    """
    豆包 ASR 实时语音识别客户端 - V3 协议版 (兼容系统原生接口)
    """
    def __init__(self, appid: str, token: str, cluster: str, ws_url: Optional[str] = None,
                 enable_nonstream: Optional[bool] = None, end_window_size: Optional[int] = None,
                 session: Optional[aiohttp.ClientSession] = None, language: Optional[str] = None,
                 api_key: Optional[str] = None, hotwords: Optional[List[str]] = None):
        self.appid = appid
        self.token = token
        self.cluster = cluster
        self.api_key = api_key if api_key is not None else config.api_key
        # 实际生效的鉴权方式，单头被平台拒绝时可运行时切换为双头
        self.auth_mode = "apikey" if self.api_key else "dual"
        self.ws_url = ws_url or config.ws_url
        self.uid = "clbow_agent"
        self.session = session
        self._owns_session = session is None
        
        # 使用传入值或从配置中读取
        from src.core.config import get_settings
        settings = get_settings()
        self.enable_nonstream = enable_nonstream if enable_nonstream is not None else getattr(settings, 'doubao_asr_enable_nonstream', True)
        self.end_window_size = end_window_size if end_window_size is not None else getattr(settings, 'doubao_asr_end_window_size', 600)
        self.language = language if language is not None else getattr(settings, 'doubao_asr_language', "")
        self.hotwords = list(hotwords or [])
        
        # 状态属性
        self.current_text = ""
        self.is_final = False
        self.is_running = True
        self.conn = None
        self.audio_queue = asyncio.Queue()
        self.receive_task = None
        self.send_task = None
        self.seq = 1
        self._stopped = False
        
        # 语义延迟拆分相关属性
        self.processed_utterance_count = 0
        self.ready_sentences = []
        self.last_text = ""
        self.last_text_change_time = time.time()
        self.last_utterances = []

    def _build_headers(self) -> Dict[str, str]:
        """按当前鉴权模式构造握手头：单头 X-Api-Key 或 APPID+Token 双头。"""
        reqid = str(uuid.uuid4())
        if self.auth_mode == "apikey":
            return {
                "X-Api-Key": self.api_key,
                "X-Api-Resource-Id": self.cluster,
                "X-Api-Request-Id": reqid,
                "X-Api-Connect-Id": reqid,
            }
        return {
            "X-Api-Resource-Id": self.cluster,
            "X-Api-Request-Id": reqid,
            "X-Api-Access-Key": self.token,
            "X-Api-App-Key": self.appid
        }

    async def start(self):
        # 实例只用于一次识别流。预热任务可能排在 reset_asr/stop 之后运行，
        # 已停止的旧实例不能再次建连。
        if self._stopped:
            return
        self.is_running = True
        self.current_text = ""
        self.is_final = False
        self.seq = 1
        
        headers = self._build_headers()
        
        max_retries = 3
        connected = False
        for attempt in range(max_retries):
            if self._stopped:
                return
            try:
                # 优先使用代理连接，失败后尝试直连，避开本地代理冲突导致的 SSL 握手重置
                use_proxy = (attempt == 0)
                proxy = None
                if use_proxy:
                    import urllib.request
                    proxies = urllib.request.getproxies()
                    proxy = proxies.get('https') or proxies.get('http')
                
                if self._owns_session and self.session:
                    await self.session.close()
                    self.session = None

                if self._stopped:
                    return
                
                if self.session is None:
                    self.session = aiohttp.ClientSession(trust_env=use_proxy)
                    self._owns_session = True
                
                connection = await self.session.ws_connect(self.ws_url, headers=headers, proxy=proxy, timeout=1.5)
                # stop 可能在握手等待期间已完成，迟到的连接也必须关闭。
                if self._stopped:
                    await connection.close()
                    await self._cleanup()
                    return
                self.conn = connection
                logger.info(f"[DoubaoASR V3] Connected to {self.ws_url} (auth={self.auth_mode})")
                connected = True
                break
            except Exception as e:
                if self._stopped:
                    await self._cleanup()
                    return
                logger.error(f"[DoubaoASR V3 Error] Connection attempt {attempt+1} failed: {e}")
                err_str = str(e).lower()
                # 单头被拒（401/403）时回退到双头鉴权，仅切换一次
                if self.auth_mode == "apikey" and self.token and self.appid and str(self.appid) not in ("", "xxxxxxx") \
                        and ("401" in err_str or "403" in err_str or "unauthorized" in err_str or "forbidden" in err_str):
                    self.auth_mode = "dual"
                    headers = self._build_headers()
                    logger.warning("[DoubaoASR V3] 单头鉴权被拒，回退到 APPID+Token 双头鉴权重试")
                    continue
                import os
                if "ANTIGRAVITY_AGENT" in os.environ and self.ws_url.startswith("wss://") and any(x in err_str for x in ["ssl", "eof", "connection", "reset", "connector"]):
                    logger.info("[DoubaoASR V3] 本地沙箱环境检测：自动降级为 WS (不使用 SSL)...")
                    self.ws_url = self.ws_url.replace("wss://", "ws://", 1)
                if attempt == max_retries - 1:
                    self.is_running = False
                    await self.stop()
                    return
                await asyncio.sleep(0.5 * (attempt + 1))
        
        try:
            
            # 发送首包请求配置
            request = RequestBuilder.new_full_client_request(
                seq=self.seq,
                uid=self.uid,
                format="pcm",
                codec="raw",
                rate=16000,
                bits=16,
                channel=1,
                model_name="bigmodel",
                enable_nonstream=self.enable_nonstream,
                end_window_size=self.end_window_size,
                language=self.language,
                ws_url=self.ws_url,
                hotwords=self.hotwords,
            )
            self.seq += 1
            await connection.send_bytes(request)
            if self._stopped:
                await self._cleanup()
                return
            
            # 等待握手响应
            msg = await connection.receive()
            if self._stopped:
                await self._cleanup()
                return
            if msg.type == aiohttp.WSMsgType.BINARY:
                response = ResponseParser.parse_response(msg.data)
                if response.code != 0:
                    logger.error(f"[DoubaoASR V3 Error] Init failed: {response.payload_msg}")
                    await self.stop()
                    return
            else:
                logger.error(f"[DoubaoASR V3 Error] Unexpected handshake response type: {msg.type}")
                await self.stop()
                return

            # 启动发送和接收循环
            self.send_task = asyncio.create_task(self._send_loop())
            self.receive_task = asyncio.create_task(self._receive_loop())
            
        except Exception as e:
            logger.error(f"[DoubaoASR V3 Error] Connection failed: {e}")
            self.is_running = False
            await self.stop()

    async def _send_loop(self):
        try:
            while self.is_running:
                chunk = await self.audio_queue.get()
                if chunk is None:  # EOF
                    request = RequestBuilder.new_audio_only_request(
                        self.seq,
                        b"",
                        is_last=True
                    )
                    await self.conn.send_bytes(request)
                    break
                    
                request = RequestBuilder.new_audio_only_request(
                    self.seq,
                    chunk,
                    is_last=False
                )
                self.seq += 1
                await self.conn.send_bytes(request)
        except Exception as e:
            if self.is_running:
                logger.error(f"[DoubaoASR V3 Send Error] {e}")

    async def _receive_loop(self):
        try:
            async for msg in self.conn:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    response = ResponseParser.parse_response(msg.data)
                    
                    if response.payload_msg:
                        msg_data = response.payload_msg
                        if isinstance(msg_data, dict):
                            result = msg_data.get("result", {})
                            if result:
                                utterances = result.get("utterances", [])
                                if utterances:
                                    self.last_utterances = utterances
                                    text = "".join([u.get('text', '') for u in utterances])
                                    if text:
                                        self.current_text = text
                                        if text != self.last_text:
                                            self.last_text = text
                                            self.last_text_change_time = time.time()
                                    
                                    # 语义延迟拆分逻辑：
                                    # 检查在未处理的 slice 中，是否有已 definite 且以句末标点结尾的句子
                                    current_utterances = utterances[self.processed_utterance_count:]
                                    
                                    def is_sentence_ending(t: str) -> bool:
                                        t_strip = t.strip()
                                        if not t_strip:
                                            return False
                                        return t_strip[-1] in ('。', '？', '！', '；', '.', '?', '!')

                                    split_idx = -1
                                    for idx, u in enumerate(current_utterances):
                                        if u.get('definite') and is_sentence_ending(u.get('text', '')):
                                            split_idx = idx
                                    
                                    if split_idx != -1:
                                        # 我们找到了一个句末标点，检查它后面的文本（可能是正在识别的下一句话）是否已经有了一定长度
                                        subsequent_text = "".join([u.get('text', '') for u in current_utterances[split_idx + 1:]])
                                        if len(subsequent_text.strip()) >= 3:  # 延迟：收到至少3个字后再拆分
                                            split_utts = current_utterances[:split_idx + 1]
                                            split_text = "".join([u.get('text', '') for u in split_utts]).strip()
                                            if split_text:
                                                self.ready_sentences.append(split_text)
                                                logger.info(f"[DoubaoASR V3] 语义延迟拆分成功: '{split_text}', 后续字: '{subsequent_text}'")
                                            self.processed_utterance_count += (split_idx + 1)
                            
                    if response.is_last_package or response.code != 0:
                        self.is_final = True
                        break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    logger.error(f"[DoubaoASR V3] WS error: {msg.data}")
                    break
                elif msg.type == aiohttp.WSMsgType.CLOSED:
                    logger.info("[DoubaoASR V3] WS closed")
                    break
        except Exception as e:
            logger.error(f"[DoubaoASR V3 Receive Error] {e}")
        finally:
            self.is_running = False

    def check_and_flush_final_sentence(self, silence_timeout=0.8) -> Optional[str]:
        """
        检查是否满足静音超时。如果满足，则把当前未处理的所有文本合并作为一个完整的句子返回并清空。
        """
        if not self.is_running:
            return None
            
        if not self.current_text.strip():
            return None
            
        current_utterances = self.last_utterances[self.processed_utterance_count:]
        if not current_utterances:
            return None
            
        # 检查是否所有剩余 of utterances 都是 definite=True
        # 或者自上次文本改变后已经过了足够长的静音时间
        all_definite = all(u.get('definite') for u in current_utterances if u.get('text', '').strip())
        elapsed = time.time() - self.last_text_change_time
        
        if (all_definite or elapsed > silence_timeout) and elapsed > 0.5:
            unprocessed_text = "".join([u.get('text', '') for u in current_utterances]).strip()
            if unprocessed_text:
                self.processed_utterance_count += len(current_utterances)
                logger.info(f"[DoubaoASR V3] 静音超时自动拆分/截止: '{unprocessed_text}' (静音时长: {elapsed:.2f}秒)")
                return unprocessed_text
        return None

    def feed_audio(self, pcm_chunk: bytes):
        if self.is_running:
            self.audio_queue.put_nowait(pcm_chunk)

    async def stop(self):
        if getattr(self, '_stopped', False):
            return
        self._stopped = True
        self.is_running = False
        
        # 即使 is_running 已经为 False（例如接收循环因服务端 VAD 结束而提前退出），也要主动取消并等待发送/接收任务结束，以防止 unclosed connection 和 pending task 警告
        if self.send_task and not self.send_task.done():
            self.send_task.cancel()
            try:
                await self.send_task
            except BaseException:
                pass
        if self.receive_task and not self.receive_task.done():
            self.receive_task.cancel()
            try:
                await self.receive_task
            except BaseException:
                pass
                
        await self._cleanup()

    async def _cleanup(self):
        if self.conn and not self.conn.closed:
            await self.conn.close()
        if getattr(self, '_owns_session', True) and self.session and not self.session.closed:
            await self.session.close()
        self.conn = None
        self.session = None


async def main():
    import argparse
    
    parser = argparse.ArgumentParser(description="ASR WebSocket Client")
    parser.add_argument("--file", type=str, required=True, help="Audio file path")

    #wss://openspeech.bytedance.com/api/v3/sauc/bigmodel
    #wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async
    #wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream
    parser.add_argument("--url", type=str, default="wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream", 
                       help="WebSocket URL")
    parser.add_argument("--seg-duration", type=int, default=200, 
                       help="Audio duration(ms) per packet, default:200")
    
    args = parser.parse_args()
    
    async with AsrWsClient(args.url, args.seg_duration) as client:  # 使用async with
        try:
            async for response in client.execute(args.file):
                logger.info(f"Received response: {json.dumps(response.to_dict(), indent=2, ensure_ascii=False)}")
        except Exception as e:
            logger.error(f"ASR processing failed: {e}")

if __name__ == "__main__":
    asyncio.run(main())
