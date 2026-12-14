"""Opus 编解码模块

端侧 xiaozhi-esp32 使用 Opus 编码音频（16kHz/单声道/60ms帧），
服务端需要：
  - 解码上行 Opus 帧 -> PCM 16kHz（送 ASR）
  - 编码下行 PCM -> Opus 帧（通过 WebSocket 二进制帧下发）

依赖: opuslib (pip install opuslib) + 系统 libopus 共享库
"""
import os
import sys
import threading

if sys.platform == 'win32':
    _candidates = [
        os.path.join(os.path.dirname(sys.executable), 'Scripts'),
        os.path.join(os.path.dirname(sys.executable)),
        os.path.join(sys.prefix, 'Library', 'bin'),
    ]
    for _d in _candidates:
        _dll = os.path.join(_d, 'opus.dll')
        if os.path.isfile(_dll):
            try:
                os.add_dll_directory(_d)
            except Exception:
                pass
            os.environ['PATH'] = _d + os.pathsep + os.environ.get('PATH', '')
            break

try:
    import opuslib
    _OPUS_AVAILABLE = True
except Exception as _e:
    _OPUS_AVAILABLE = False
    _opus_import_error = _e


def _ensure_opus():
    if not _OPUS_AVAILABLE:
        raise RuntimeError(
            f"opuslib 不可用，请执行 pip install opuslib 并确保系统已安装 libopus 共享库。"
            f"原始错误: {_opus_import_error}"
        )


class OpusDecoder:
    """Opus 解码器：将端侧发来的 Opus 帧解码为 PCM int16 bytes"""

    def __init__(self, sample_rate=16000, channels=1):
        _ensure_opus()
        self.sample_rate = sample_rate
        self.channels = channels
        self._decoder = opuslib.Decoder(sample_rate, channels)

    def decode(self, opus_data, frame_size):
        """解码单个 Opus 帧

        Args:
            opus_data: Opus 编码字节串
            frame_size: 该帧的采样数（如 16kHz/60ms = 960）

        Returns:
            PCM int16 bytes
        """
        return self._decoder.decode(opus_data, frame_size)


class OpusStreamEncoder:
    """流式 Opus 编码器：送入连续 PCM，按帧输出 Opus 编码字节

    线程安全：可在 TTS 子线程中 feed，主线程中读取结果。
    """

    def __init__(self, sample_rate=16000, channels=1, frame_duration_ms=60,
                 application='voip', bitrate=-1):
        _ensure_opus()
        self.sample_rate = sample_rate
        self.channels = channels
        self.frame_duration_ms = frame_duration_ms
        self.frame_size = sample_rate * frame_duration_ms // 1000
        self.frame_bytes = self.frame_size * channels * 2
        self._encoder = opuslib.Encoder(sample_rate, channels, application)
        if bitrate > 0:
            self._encoder.bitrate = bitrate
        self._buffer = bytearray()
        self._lock = threading.Lock()

    def feed(self, pcm_bytes):
        """送入 PCM bytes，返回已凑齐的 Opus 帧列表

        Args:
            pcm_bytes: PCM int16 bytes（长度任意）

        Returns:
            list[bytes]：每个元素是一个 Opus 编码帧
        """
        frames = []
        with self._lock:
            self._buffer.extend(pcm_bytes)
            while len(self._buffer) >= self.frame_bytes:
                chunk = bytes(self._buffer[:self.frame_bytes])
                del self._buffer[:self.frame_bytes]
                frame = self._encoder.encode(chunk, self.frame_size)
                frames.append(frame)
        return frames

    def flush(self):
        """编码缓冲区中不足一帧的剩余数据（补零到完整帧）

        Returns:
            list[bytes]：0 或 1 个 Opus 帧
        """
        frames = []
        with self._lock:
            if len(self._buffer) > 0:
                padded = bytes(self._buffer) + b'\x00' * (self.frame_bytes - len(self._buffer))
                self._buffer.clear()
                frame = self._encoder.encode(padded, self.frame_size)
                frames.append(frame)
        return frames

    def reset(self):
        """清空缓冲区"""
        with self._lock:
            self._buffer.clear()