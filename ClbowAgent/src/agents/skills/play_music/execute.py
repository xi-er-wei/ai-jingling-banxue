import os
import json
import urllib.request
import urllib.parse
import shutil
import random
import re
import miniaudio
import wave
import numpy as np
import requests

# 泛指词：用户没有指明具体歌名，不上网搜，直接本地随机播
_GENERIC_TERMS = ["随机", "热歌榜", "音乐", "歌曲", "听歌", "随便", "歌"]

# 在线音源请求头：缺 UA / Referer 时接口可能返回 404 页面
_ONLINE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://music.163.com/",
}


def _search_online(song_name: str):
    """在线搜歌，返回 (音频直链, 歌名)；失败返回 (None, None)。

    两步：先搜索拿到歌曲 id，再逐个换取音频直链。
    坑：没有版权的歌会返回 HTTP 200，但内容其实是 HTML 404 页，
    所以必须校验 Content-Type 是否为 audio/*，不能只看状态码。
    """
    limit = 5
    try:
        resp = requests.get(
            "https://music.163.com/api/search/get/web",
            params={"s": song_name, "type": 1, "limit": limit, "offset": 0},
            headers=_ONLINE_HEADERS,
            timeout=8,
        )
        songs = (resp.json().get("result") or {}).get("songs") or []
    except Exception as e:
        print(f"[音乐服务] 在线搜索异常: {e}")
        return None, None

    if not songs:
        print(f"[音乐服务] 在线搜索无结果: {song_name}")
        return None, None

    for song in songs[:limit]:
        song_id = song.get("id")
        title = song.get("name") or song_name
        try:
            outer = f"https://music.163.com/song/media/outer/url?id={song_id}.mp3"
            probe = requests.get(
                outer, headers=_ONLINE_HEADERS, timeout=8, allow_redirects=True, stream=True
            )
            content_type = probe.headers.get("Content-Type", "")
            direct_url = probe.url
            probe.close()
            if content_type.startswith("audio/"):
                print(f"[音乐服务] 在线命中: {title} (id={song_id})")
                return direct_url, title
        except Exception as e:
            print(f"[音乐服务] 直链探测失败 id={song_id}: {e}")

    print(f"[音乐服务] 搜到 {len(songs)} 首但均无可用版权直链，回落本地曲库")
    return None, None


def execute(song_name: str, **kwargs) -> str:
    """搜索、下载并播放指定的音乐。"""
    try:
        # 在线优先：先上网搜；搜不到或没有可用版权直链，再回落本地曲库。
        audio_url = None
        online_title = None
        if song_name and song_name not in _GENERIC_TERMS:
            audio_url, online_title = _search_online(song_name)
        
        # 默认使用网络 fallback
        local_music_path = None
        
        # 如果搜索失败，尝试使用本地备用音乐
        if not audio_url:
            print(f"[音乐服务] 未能找到 {song_name} 的有效链接，尝试在本地寻找。")
            
            # 更新：现在音乐库已直接挪动到本 Skill 的 resources 目录下统一管理
            skill_dir = os.path.dirname(__file__)
            music_dir = os.path.join(skill_dir, "resources", "music")
            
            print(f"[音乐服务] 扫描本地备用曲库目录: {music_dir}")
            
            valid_exts = ('.mp3', '.wav', '.flac', '.m4a')
            music_files = []
            
            if os.path.exists(music_dir):
                for f in os.listdir(music_dir):
                    if f.lower().endswith(valid_exts):
                        music_files.append(os.path.join(music_dir, f))
            
            # 泛指词：用户没有指明具体歌名，直接随机播
            generic_terms = ["随机", "热歌榜", "音乐", "歌曲", "听歌", "随便", "歌"]

            # 歌名模糊匹配：去掉空白与标点后互相包含即算命中。
            # 原逻辑不管点什么都一律 random.choice，导致“点《十年》却播别的、还提示未能找到”。
            def _norm(s: str) -> str:
                return re.sub(r'[\s\-_·、,，。.!！?？《》<>“”‘’()（）\[\]【】]', '', str(s)).lower()

            matched_path = None
            if song_name and song_name not in generic_terms:
                target = _norm(song_name)
                if target:
                    for path in music_files:
                        title = _norm(os.path.splitext(os.path.basename(path))[0])
                        if title and (target in title or title in target):
                            matched_path = path
                            break

            if matched_path:
                # 命中用户点名的歌：播这一首，并如实播报
                local_music_path = matched_path
                matched_title = os.path.splitext(os.path.basename(matched_path))[0]
                print(f"[音乐服务] 本地曲库命中: {matched_title}")
                message = f"好的，正在为您播放《{matched_title}》"
            elif music_files:
                local_music_path = random.choice(music_files)
                default_music_name = os.path.splitext(os.path.basename(local_music_path))[0]
                
                # 如果大模型传入的是泛指词，避免说出“未能找到您点的《随机》”这种尴尬的播报
                generic_terms = ["随机", "热歌榜", "音乐", "歌曲", "听歌", "随便", "歌"]
                display_name = "歌曲" if song_name in generic_terms else f"《{song_name}》"
                
                message = f"很抱歉，未能找到您点的{display_name}，正在为您随机播放一首音乐：{default_music_name}"
            else:
                # 如果本地也没音乐，回退到网络测试音频
                print("[音乐服务] 本地 music 目录为空，使用网络备用音频。")
                default_music_name = "动感电子纯音乐 (SoundHelix)"
                audio_url = 'https://www.soundhelix.com/examples/mp3/SoundHelix-Song-1.mp3'
                
                generic_terms = ["随机", "热歌榜", "音乐", "歌曲", "听歌", "随便", "歌"]
                display_name = "歌曲" if song_name in generic_terms else f"《{song_name}》"
                
                message = f"很抱歉，未能找到您点的{display_name}，正在为您随机播放一首音乐：{default_music_name}"
        else:
            message = f"好的，正在为您播放《{online_title or song_name}》"
            
        # 获取源音频文件路径
        temp_audio = "temp_download"
        if local_music_path:
            # 解决 miniaudio 在 Windows 无法识别中文路径的问题，先复制为临时文件
            ext = os.path.splitext(local_music_path)[1]
            source_file = temp_audio + ext
            shutil.copyfile(local_music_path, source_file)
        elif audio_url:
            # 整首歌有几 MB，超时需放宽；分块写入，避免整首歌一次性读进内存
            source_file = temp_audio + ".mp3"
            with requests.get(audio_url, headers=_ONLINE_HEADERS, timeout=60, stream=True) as resp:
                resp.raise_for_status()
                with open(source_file, 'wb') as out_file:
                    for chunk in resp.iter_content(65536):
                        if chunk:
                            out_file.write(chunk)
        else:
            return json.dumps({
                "action": "play_music",
                "success": False,
                "message": "哎呀，这首歌曲暂时放不出来，我们换一首试试吧"
            }, ensure_ascii=False)
            
        # 使用 miniaudio 将源文件解码为 16kHz, 16-bit, Mono PCM 格式
        audio = miniaudio.decode_file(source_file, sample_rate=16000, nchannels=1)
        
        # 峰值归一化到 85%: 流行音乐满电平直接播会硬件削波破音，需压到安全上限；
        # 而录音电平本就偏低的歌自动增益到同一响度。(替代原固定 0.3 一刀切衰减导致整体偏小声)
        samples = np.frombuffer(audio.samples, dtype=np.int16).astype(np.float32)
        peak = float(np.max(np.abs(samples))) if samples.size else 0.0
        if peak > 1.0:
            gain = (32767.0 * 0.85) / peak
            samples = np.clip(samples * gain, -32767, 32767)
        # 全局统一音量 audio_volume (与 TTS 语音共用同一配置, 同步调节两者音量)
        try:
            from src.core.config import get_settings
            volume = get_settings().audio_volume
        except Exception:
            volume = 1.0
        samples = (samples * volume).astype(np.int16)
        
        # 注意要把 cache 保存到跟原来一样的相对位置 (应该是项目根目录或者哪里)
        # 根据原代码 `cache_wav = "play_music_cache.wav"`，在根目录执行时会存在根目录。这里使用绝对路径。
        cache_wav = os.path.join(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")), "play_music_cache.wav")
        with wave.open(cache_wav, 'wb') as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(samples.tobytes())
            
        if os.path.exists(source_file):
            os.remove(source_file)
            
        # 返回 JSON 指令格式，让后续调度器拦截并播放
        result = {
            "action": "play_music",
            "audio_file": cache_wav,
            "message": message
        }
        return json.dumps(result, ensure_ascii=False)
        
    except Exception as e:
        # 清理可能残留的临时文件
        if 'source_file' in locals() and os.path.exists(source_file):
            os.remove(source_file)
        # 返回合法 JSON：纯字符串会让 chat_agent 的 json.loads 抛错并被静默吞掉，
        # 进而落到“第二次 LLM 请求”那条脆弱链路（大模型再失败就报“网络开了个小差”）。
        return json.dumps({
            "action": "play_music",
            "success": False,
            "message": "哎呀，这首歌曲暂时放不出来，我们换一首试试吧"
        }, ensure_ascii=False)
