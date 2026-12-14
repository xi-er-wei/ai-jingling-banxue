import json
from datetime import datetime
from enum import IntEnum

class Emotion(IntEnum):
    """
    设备表情枚举
    使用数字表示以减小数据包体积，提升解析速度
    """
    IDLE = 0       # 待机/沉睡
    CHAT = 1       # 聊天/讲解 (默认交互)
    STORY = 2      # 讲故事
    MUSIC = 3      # 听音乐


class DeviceStateProtocol:
    """
    设备控制协议封装类
    负责生成向开发板下发的 JSON 格式控制状态数据
    """
    
    @staticmethod
    def build_sync_state(emotion_code: int = Emotion.CHAT) -> str:
        """
        构建状态同步包 (包含当前精确时间和表情状态)
        
        Args:
            emotion_code (int): 表情状态码，推荐使用 Emotion 枚举
            
        Returns:
            str: 压缩的 JSON 字符串，可以直接通过 WebSocket send 下发
        """
        now = datetime.now()
        
        payload = {
            "cmd": "sync_state",
            "data": {
                "datetime": {
                    "year": now.year,
                    "month": now.month,
                    "day": now.day,
                    "weekday": now.isoweekday(),  # 1表示星期一，7表示星期日
                    "hour": now.hour,
                    "minute": now.minute,
                    "second": now.second
                },
                "emotion": int(emotion_code)
            }
        }
        
        # 使用 separators=(',', ':') 移除多余空格，压缩数据体积，最大化传输速率
        return json.dumps(payload, separators=(',', ':'))

class XiaozhiProtocol:
    """
    xiaozhi-esp32 端侧兼容的控制协议封装类。
    端侧按 JSON 文本帧的 "type" 字段分发消息，支持:
      tts / stt / llm / notify / system / mcp / alert
    """

    # 表情码 -> 端侧 emotion 字符串映射
    _EMOTION_MAP = {
        Emotion.IDLE: "neutral",
        Emotion.CHAT: "happy",
        Emotion.STORY: "happy",
        Emotion.MUSIC: "happy",
    }

    @staticmethod
    def build_tts_state(state, text=None):
        """构建 TTS 状态消息

        Args:
            state: "start" | "stop" | "sentence_start"
            text: 句子文本（sentence_start 时附带）
        """
        payload = {"type": "tts", "state": state}
        if text is not None:
            payload["text"] = text
        return json.dumps(payload, separators=(',', ':'))

    @staticmethod
    def build_listen_state(state):
        """构建监听状态消息（服务器通知端侧监听状态变化）

        Args:
            state: "start" | "stop"
            "stop" 通知端侧停止监听，回到 idle
        """
        return json.dumps({"type": "listen", "state": state}, separators=(',', ':'))

    @staticmethod
    def build_stt_text(text, is_final=False):
        """中间结果供字幕显示，最终结果携带完整文本供设备提交作答。"""
        return json.dumps({"type": "stt", "text": text, "is_final": bool(is_final)}, separators=(',', ':'))

    @staticmethod
    def build_llm_emotion(emotion_code=Emotion.CHAT):
        """构建 LLM 表情消息"""
        emotion_str = XiaozhiProtocol._EMOTION_MAP.get(emotion_code, "happy")
        return json.dumps({"type": "llm", "emotion": emotion_str}, separators=(',', ':'))

    @staticmethod
    def build_llm_emotion_done():
        """构建 LLM 回复结束消息"""
        return json.dumps({"type": "llm", "emotion": "neutral"}, separators=(',', ':'))

    @staticmethod
    def build_ui_scene(scene, **fields):
        """构建屏幕场景切换/单词卡消息（type=ui）。

        Args:
            scene: "idle" | "chat" | "word" | "music"
            可选字段（scene=word 时）:
              word/phonetic/root/trans: 字符串
              index/total: 数字（听写进度）
            scene=music 时:
              title: 歌名, playing: bool
        """
        payload = {"type": "ui", "scene": scene}
        payload.update({k: v for k, v in fields.items() if v is not None})
        return json.dumps(payload, separators=(',', ':'))

