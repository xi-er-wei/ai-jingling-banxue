import os
import io
import time
import urllib.request
import tarfile
import numpy as np
import sherpa_onnx
from scipy.signal import resample_poly

class TTSVoice:
    """
    基于 Sherpa-ONNX 和 Kokoro-multi-lang-v1.1 的全本地双语合成引擎。
    """

    def __init__(self):
        print("\n[TTSVoice] 正在初始化次世代 Kokoro (高音质多音色) 本地引擎...")
        self.tts = None
        self.tts_ready = False
        # Kokoro v1.1-zh (103音色版) 的音色分布：
        # 0~2: 英文音色 (af_maple, af_sol, bf_vale)
        # 3~55 左右: zf_ 系列（全部是中文女声/童声，包含各种风格）
        # 56~102 左右: zm_ 系列（全部是中文男声/童声男声）
        #
        # 如果您需要【男生/小男孩/孙悟空】的声音，请在 60 ~ 100 之间挑选！
        # 50: zm_yunxi (云希 - 活泼小男孩/非常适合做孙悟空的声音)
        # 51: zm_yunxia (云夏 - 男生小孩/正太音)
        # 49: zm_yunjian (云健 - 成熟男声)
        self.default_sid = 50
        from src.core.config import get_settings
        self.volume = get_settings().audio_volume
        self._init_model()

    def _init_model(self):
        model_dir = os.path.join(os.path.dirname(__file__), "models")
        os.makedirs(model_dir, exist_ok=True)
        
        model_name = "kokoro-multi-lang-v1_1"
        model_path = os.path.join(model_dir, model_name)
        
        if not os.path.exists(model_path):
            print(f"[TTSVoice] 缺少模型，请手动下载 {model_name} 放到 {model_dir} 目录。")
            return

        try:
            print("[TTSVoice] 正在加载模型进内存...")
            # 自动收集所有的 rule.fst 文件
            fst_files = [os.path.join(model_path, f) for f in os.listdir(model_path) if f.endswith('.fst')]
            rule_fsts_str = ",".join(fst_files)

            config = sherpa_onnx.OfflineTtsConfig(
                model=sherpa_onnx.OfflineTtsModelConfig(
                    kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(
                        model=os.path.join(model_path, "model.onnx"),
                        voices=os.path.join(model_path, "voices.bin"),
                        tokens=os.path.join(model_path, "tokens.txt"),
                        data_dir=os.path.join(model_path, "espeak-ng-data"),
                        dict_dir=os.path.join(model_path, "dict"),
                        lexicon=f"{os.path.join(model_path, 'lexicon-us-en.txt')},{os.path.join(model_path, 'lexicon-zh.txt')}",
                    ),
                    provider="cpu",
                    num_threads=2,
                ),
                rule_fsts=rule_fsts_str,
                max_num_sentences=1,
            )
            self.tts = sherpa_onnx.OfflineTts(config)
            self.tts_ready = True
            print(f"[TTSVoice] Kokoro 引擎加载成功！(默认音色 ID: {self.default_sid})")
        except Exception as e:
            print(f"[TTSVoice] 模型加载失败: {e}")

    def generate_speech(self, text, callback=None, sample_rate=16000, speed=1.0):
        if not self.tts_ready or not text or not text.strip():
            return True

        import hashlib
        # 计算文本和采样率、音色的 MD5 哈希作为缓存文件名
        hash_input = f"{text}_{sample_rate}_{self.default_sid}_{speed}_{self.volume}".encode('utf-8')
        text_hash = hashlib.md5(hash_input).hexdigest()
        cache_dir = os.path.join(os.path.dirname(__file__), "tts_cache")
        os.makedirs(cache_dir, exist_ok=True)
        cache_file = os.path.join(cache_dir, f"{text_hash}.pcm")
        
        # 如果缓存文件存在，直接读取播放，不调用推理，实现零延迟响应
        if os.path.exists(cache_file):
            print(f"[TTSVoice] 命成本地 TTS 缓存: '{text}' -> {cache_file}，直接播放...")
            try:
                with open(cache_file, "rb") as f:
                    chunk_size = 4096
                    while True:
                        chunk = f.read(chunk_size)
                        if not chunk:
                            break
                        if callback:
                            callback(chunk)
                return True
            except Exception as e:
                print(f"[TTSVoice] 读取缓存失败: {e}，将重新调用本地引擎合成...")

        t_start = time.time()
        print(f"  -> [TTS 探针] [Kokoro] 开始合成: '{text}'")

        try:
            actual_speed = speed * 0.95 # 恢复 1.0 的正常语速，避免加速导致机械感
            audio = self.tts.generate(text, sid=self.default_sid, speed=actual_speed)
            
            t_generated = time.time()
            print(f"  -> [TTS 探针] [Kokoro] 模型推理完成，耗时: {t_generated - t_start:.3f} 秒")
            
            if len(audio.samples) == 0:
                print("  -> [TTS 探针] [Kokoro] 警告：合成音频为空！")
                return True
                
            audio_data = np.array(audio.samples, dtype=np.float32)
            original_sr = audio.sample_rate

            # === 核心优化：去除模型自带的前后静音空白 ===
            # 模型在单句合成时往往会在句首和句尾生成几百毫秒的绝对静音，这会导致连续对话听起来一卡一卡的、充满机械停顿。
            threshold = 0.005 # 极低的音量阈值
            non_silence = np.where(np.abs(audio_data) > threshold)[0]
            if len(non_silence) > 0:
                # 找到有效音频的起止点，保留开头 30ms 和结尾 80ms 以保证自然过渡（防止削掉气声）
                start_i = max(0, non_silence[0] - int(original_sr * 0.03))
                end_i = min(len(audio_data), non_silence[-1] + int(original_sr * 0.08))
                audio_data = audio_data[start_i:end_i]

            if original_sr != sample_rate:
                audio_data = resample_poly(audio_data, sample_rate, original_sr)

            # 提升整体响度：峰值归一化后做 tanh 软限幅压缩，拉高平均音量且避免硬削波破音
            max_val = np.max(np.abs(audio_data))
            if max_val > 0:
                # 先归一化到满幅 [-1, 1]
                audio_data = audio_data / max_val
                # tanh 软限幅固定压缩强度 (拉高平均响度, 压缩动态范围)
                audio_data = np.tanh(audio_data * 2)
                # 重新归一化峰值到 0.98 满幅，保留少量余量防破音
                peak = np.max(np.abs(audio_data))
                if peak > 0:
                    audio_data = audio_data / peak * 0.98
                # 全局统一音量 audio_volume (与音乐播放共用同一配置, 同步调节两者音量)
                audio_data = audio_data * self.volume
            
            pcm_int16 = (audio_data * 32767).astype(np.int16)
            pcm_bytes = pcm_int16.tobytes()
            
            # 将生成的 PCM 数据存入本地缓存文件
            try:
                with open(cache_file, "wb") as f:
                    f.write(pcm_bytes)
                print(f"[TTSVoice] 已成功将本地推理语音存入本地缓存: {cache_file}")
            except Exception as cache_err:
                print(f"[TTSVoice] 保存缓存文件失败: {cache_err}")
            
            chunk_size = 4096
            if callback:
                for i in range(0, len(pcm_bytes), chunk_size):
                    chunk = pcm_bytes[i:i + chunk_size]
                    callback(chunk)
                    
            print(f"  -> [TTS 探针] [Kokoro] 处理完毕，总耗时: {time.time() - t_start:.3f} 秒")

        except Exception as e:
            print(f"[TTSVoice] Local Synthesis error: {e}")

        return True
