import os
import sys
import glob
import time
from datetime import datetime
import re
import requests
import json
import soundfile as sf
import numpy as np
import asyncio
import concurrent.futures
import sherpa_onnx
import tarfile
import urllib.request
from src.agents import create_chat_agent
from src.websocket.tts_voice import TTSVoice

# Suppress warnings
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"

def tprint(*args, **kwargs):
    """带时分秒前缀的打印函数"""
    now = datetime.now().strftime("%H:%M:%S")
    if "end" in kwargs and kwargs["end"] == "":
        # 如果是不换行打印（如流式输出），先打印换行或直接原样输出，这里稍微复杂一点
        # 对于连续流式输出 token，我们不应该在每个 token 前加时间
        pass 
    else:
        print(f"[{now}] ", end="")
    print(*args, **kwargs)

class VoiceAssistant:
    def __init__(self):
        from src.core.config import get_settings
        settings = get_settings()
        self.settings = settings
        
        # Configure ASR
        if settings.enable_doubao_asr and settings.doubao_asr_appid and settings.doubao_asr_token:
            tprint("[VoiceAssistant] 配置文件已开启火山引擎 ASR，将使用豆包实时流式语音识别...")
            self.is_cloud_asr = True
            from src.websocket.asr_doubao import DoubaoASRClient
            self.cloud_asr_client = None
        else:
            tprint("[VoiceAssistant] Loading Sherpa-ONNX local model...")
            self.is_cloud_asr = False
            self.init_local_asr()

        # Initialize TTS
        if settings.enable_doubao_tts and settings.doubao_tts_resource_id:
            tprint("[VoiceAssistant] 配置文件已开启火山引擎 TTS，正在初始化云端豆包语音...")
            from src.websocket.tts_doubao import DoubaoTTS
            self.tts_voice = DoubaoTTS()
        else:
            tprint("[VoiceAssistant] 采用默认配置：正在初始化本地 Kokoro TTS 框架...")
            from src.websocket.tts_voice import TTSVoice
            self.tts_voice = TTSVoice()
            
        # Initialize Chat Agent with memory
        tprint("[VoiceAssistant] Initializing Chat Agent...")
        self.chat_agent = create_chat_agent()
        self.http_session = None

    async def get_http_session(self):
        if self.http_session is None or self.http_session.closed:
            import aiohttp
            self.http_session = aiohttp.ClientSession()
        return self.http_session

    def init_local_asr(self):
        model_dir = os.path.join(os.path.dirname(__file__), "models")
        os.makedirs(model_dir, exist_ok=True)
        
        # 根据配置决定加载的本地 ASR 模型
        local_model_type = getattr(self.settings, 'local_asr_model', 'bilingual').lower().strip()
        if local_model_type == 'english':
            model_name = "sherpa-onnx-streaming-zipformer-en-2023-06-26"
        else:
            model_name = "sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20"
            
        model_path = os.path.join(model_dir, model_name)
        
        # Download if not exists
        if not os.path.exists(model_path):
            tprint(f"[VoiceAssistant] Model not found. Downloading {model_name}...")
            url = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{model_name}.tar.bz2"
            tar_path = os.path.join(model_dir, f"{model_name}.tar.bz2")
            try:
                urllib.request.urlretrieve(url, tar_path)
                tprint("[VoiceAssistant] Download complete. Extracting...")
                with tarfile.open(tar_path, "r:bz2") as tar:
                    tar.extractall(path=model_dir)
                os.remove(tar_path)
                tprint("[VoiceAssistant] Extraction complete.")
            except Exception as e:
                tprint(f"[VoiceAssistant] Error downloading model: {e}")
                return
        
        # Configure recognizer
        tprint(f"[VoiceAssistant] Configuring OnlineRecognizer using {model_name}...")
        
        def find_onnx_file(prefix, prefer_int8=False):
            if prefer_int8:
                for f in os.listdir(model_path):
                    if f.startswith(prefix) and f.endswith(".int8.onnx"):
                        return os.path.join(model_path, f)
            for f in os.listdir(model_path):
                if f.startswith(prefix) and f.endswith(".onnx") and not f.endswith(".int8.onnx"):
                    return os.path.join(model_path, f)
            for f in os.listdir(model_path):
                if f.startswith(prefix) and f.endswith(".onnx"):
                    return os.path.join(model_path, f)
            raise FileNotFoundError(f"Could not find {prefix} onnx file in {model_path}")
 
        encoder_file = find_onnx_file("encoder", prefer_int8=True)
        decoder_file = find_onnx_file("decoder", prefer_int8=False)
        joiner_file = find_onnx_file("joiner", prefer_int8=True)
 
        self.recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
            encoder=encoder_file,                                 
            decoder=decoder_file,                                 
            joiner=joiner_file,                                   
            tokens=os.path.join(model_path, "tokens.txt"),        
            num_threads=2,                                        
            decoding_method="modified_beam_search",                      
            max_active_paths=6,  # 增大活跃路径数量以提升识别准确率，特别是在英语和复杂声学环境下
            enable_endpoint_detection=True,                       
            rule1_min_trailing_silence=120.0,                     
            rule2_min_trailing_silence=0.8,                       
            rule3_min_utterance_length=20.0,                      
        )

    def create_asr_stream(self):
        """Creates and returns a new ASR stream."""
        if self.is_cloud_asr or not hasattr(self, 'recognizer'):
            return None
        return self.recognizer.create_stream()

    def feed_asr_stream(self, stream, pcm_data, sample_rate=32000):
        """Feed PCM chunks to the streaming ASR."""
        try:
            samples = np.frombuffer(pcm_data, dtype=np.int16).astype(np.float32)
            samples /= 32768.0
            
            # Sherpa-onnx zipformer model requires 16000 Hz. Downsample if needed.
            if sample_rate == 32000:
                samples = samples[::2]
                
            stream.accept_waveform(16000, samples)
            while self.recognizer.is_ready(stream):
                self.recognizer.decode_stream(stream)
        except Exception as e:
            tprint(f"PCM Transcription Stream Error: {e}")

    def get_asr_result(self, stream):
        """Gets the final transcribed text."""
        stream.input_finished()
        while self.recognizer.is_ready(stream):
            self.recognizer.decode_stream(stream)
        result = self.recognizer.get_result(stream)
        tprint(f"[ASR DEBUG] Raw recognizer result: '{result}'")
        return result

    def process_text(self, text, tts_callback=None, sample_rate=16000, chat_agent=None,
                     sentence_callback=None, music_callback=None):
        """
        Main Pipeline for text:
        1. LLM (Doubao): Text -> Text Stream
        2. TTS (Edge-TTS): Text -> PCM Stream -> Client

        Args:
            chat_agent: 可选的独立 ChatAgent 实例（多设备会话记忆隔离）。
                        若为 None 则使用 self.chat_agent。
            sentence_callback: 可选回调，每切出一句待合成文本时调用一次，
                               用于把该句文本下发到设备屏幕（逐句显示）。
            music_callback: 可选回调，技能返回 [ACTION:PLAY_MUSIC:path] 时调用一次，
                            只把文件路径交出去；真正的推流由调用方在回答播完后进行
                            （以便支持暂停/续播，且不阻塞本轮 TTS）。
        """
        start_total = time.time()
        
        if not text:
            return

        tprint(f"\n[用户]: {text}")
        
        llm_start = time.time()
        
        sentence_buffer = ""
        full_reply = ""
        tts_duration = 0.0
        
        first_token_time = None
        first_audio_byte_time = None
        
        # 拦截原始的 tts_callback，以精准测量第一包音频真正产生的时间
        def intercept_tts_callback(chunk):
            nonlocal first_audio_byte_time
            if first_audio_byte_time is None:
                first_audio_byte_time = time.time()
                delay = first_audio_byte_time - start_total
                tprint(f"\n>>> [系统提示] ★★★ 第一段语音已合成并下发！★★★ 距用户说完耗时: {delay:.3f} 秒\n")
            if tts_callback:
                tts_callback(chunk)

        # 对于流式 token 的打印，这里特殊处理一下前缀
        now = datetime.now().strftime("%H:%M:%S")
        print(f"[{now}] [AI]: ", end="", flush=True)
        
        pending_audio_files = []
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as tts_executor:
            try:
                agent = chat_agent if chat_agent is not None else self.chat_agent
                for token in agent.stream(text):
                    if not token:
                        continue
                        
                    if token.startswith("[ACTION:PLAY_MUSIC:"):
                        audio_file = token.split(":", 2)[2].strip("]")
                        pending_audio_files.append(audio_file)
                        continue
                        
                    if first_token_time is None:
                        first_token_time = time.time()
                        
                    sentence_buffer += token
                    full_reply += token
                    print(token, end="", flush=True)
                    
                    # 优化：按完整句子切分（。！？）。
                    # 避免小数点被切分（例如 3.14 不会被切开）
                    if re.search(r'[。！？\!\?]|(?<!\d)\.(?!\d)', sentence_buffer):
                        sentence_to_synth = sentence_buffer.strip()
                        tts_start = time.time()
                        
                        if sentence_callback and sentence_to_synth:
                            sentence_callback(sentence_to_synth)
                        
                        tts_executor.submit(
                            self.tts_voice.generate_speech, 
                            sentence_to_synth, 
                            callback=intercept_tts_callback, 
                            sample_rate=sample_rate
                        )
                        
                        tts_duration += (time.time() - tts_start)
                        sentence_buffer = ""
                        
                if sentence_buffer.strip():
                    tts_start = time.time()
                    if sentence_callback:
                        sentence_callback(sentence_buffer.strip())
                    tts_executor.submit(
                        self.tts_voice.generate_speech,
                        sentence_buffer.strip(),
                        callback=intercept_tts_callback,
                        sample_rate=sample_rate
                    )
                    tts_duration += (time.time() - tts_start)
                    
                # 音乐不再在这里同步播放：它会在 ThreadPoolExecutor(max_workers=1) 里
                # 独占线程，把同一轮里后续的 TTS 全堵在后面（听感：回复卡住）。
                # 改为只把文件路径交回上层，由 audio_server 在回答播完后推流，
                # 这样才能支持"打断只暂停、说停下才真停"。
                for audio_file in pending_audio_files:
                    if music_callback:
                        music_callback(audio_file)
                    else:
                        tprint(f"[音乐跳过] 未提供 music_callback，忽略: {audio_file}")
                    
            except Exception as e:
                tprint(f"\n[流式处理异常]: {e}")
                if not full_reply.strip():
                    tts_executor.submit(
                        self.tts_voice.generate_speech,
                        "不好意思，网络似乎开了个小差，请您重试一下。",
                        callback=intercept_tts_callback,
                        sample_rate=sample_rate
                    )
            
        print() 
        llm_duration = time.time() - llm_start - tts_duration
        
        total_duration = time.time() - start_total
        
        first_token_delay = (first_token_time - llm_start) if first_token_time else 0.0
        first_audio_delay = (first_audio_byte_time - start_total) if first_audio_byte_time else total_duration
        
        tprint("========== 处理耗时统计 ==========")
        tprint(f"1. ASR 耗时: ~0.00 秒 (流式无感解码)")
        tprint(f"2. LLM 首字延迟: {first_token_delay:.2f} 秒 (大模型反应极快)")
        tprint(f"★ 极速总响应延迟: {first_audio_delay:.2f} 秒 (语音结束 -> TTS首包发声!)")
        tprint(f"---------------------------------")
        tprint(f"  * LLM 总耗时: {max(0, llm_duration):.2f} 秒 (包含生成整段话的全部流式时间)")
        tprint(f"  * TTS 总耗时: {tts_duration:.2f} 秒")
        tprint("=================================\n")
