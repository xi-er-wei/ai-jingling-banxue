"""配置模块：使用 pydantic-settings 管理配置

本模块提供以下功能：
- Settings 类：统一的配置管理，支持从 .env 文件读取
- get_effective_llm_config：获取当前 LLM 供应商的 API 配置
- get_settings：获取全局配置单例

支持的 LLM 供应商：openai, deepseek, kimi, doubao, qwen, maas
"""
import os
from pathlib import Path
from functools import lru_cache
from typing import Literal, Optional
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# 获取项目根目录 (假设该文件位于 src/core/config.py)
BASE_DIR = Path(__file__).resolve().parent.parent.parent
ENV_FILE_PATH = BASE_DIR / ".env"

# LLM 供应商类型定义
LLMProvider = Literal["openai", "deepseek", "kimi", "doubao", "qwen", "maas"]

class Settings(BaseSettings):
    """全局配置类
    
    通过环境变量或 .env 文件配置系统参数。
    与大小写无关.
    所有字段都有默认值，可以在 .env 文件中覆盖。
    """
    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE_PATH),
        env_file_encoding="utf-8",
        case_sensitive=False
    )
    
    # LLM 相关配置
    llm_provider: LLMProvider = Field(default="doubao")  # 默认使用 deepseek
    openai_api_key: str = Field(default="")  # OpenAI API Key
    deepseek_api_key: Optional[str] = Field(default=None)  # DeepSeek API Key
    moonshot_api_key: Optional[str] = Field(default=None)  # Kimi (Moonshot) API Key
    doubao_api_key: Optional[str] = Field(default=None)  # 豆包 API Key
    dashscope_api_key: Optional[str] = Field(default=None)  # 通义千问 API Key
    maas_api_key: str = Field(default="")  # 华为云 MaaS (ModelArts Studio) API Key
    openai_api_base: Optional[str] = Field(default=None)  # 自定义 API 地址

    llm_model: str = Field(default="")  # 自定义模型名称
    llm_temperature: float = Field(default=0.7, ge=0.0, le=2.0)  # LLM 温度参数

    # 各供应商 API 基础地址（可通过 .env 覆盖）
    openai_base_url: str = Field(default="https://api.openai.com/v1")
    deepseek_base_url: str = Field(default="https://api.deepseek.com")
    kimi_base_url: str = Field(default="https://api.moonshot.cn/v1")
    doubao_base_url: str = Field(default="https://ark.cn-beijing.volces.com/api/v3")
    qwen_base_url: str = Field(default="https://dashscope.aliyuncs.com/compatible-mode/v1")
    maas_base_url: str = Field(default="")  # 华为云 MaaS OpenAI 兼容地址，以控制台“在线推理→调用说明”为准

    # 各供应商默认模型（可通过 .env 覆盖）
    openai_default_model: str = Field(default="gpt-4o-mini")
    deepseek_default_model: str = Field(default="deepseek-chat")
    kimi_default_model: str = Field(default="kimi-k2.5")
    doubao_default_model: str = Field(default="doubao-1-5-lite-32k-250115")  # 延时极低，推荐用于对话
    qwen_default_model: str = Field(default="qwen-turbo")
    maas_default_model: str = Field(default="")  # 华为云 MaaS 默认模型名，以控制台实际可用模型为准
    
    # 火山引擎 (豆包) TTS 语音合成配置 (V3 WebSocket API)
    enable_doubao_tts: bool = Field(default=False)  # 是否启用豆包 TTS
    doubao_tts_api_key: str = Field(default="")  
    doubao_tts_appid: str = Field(default="")
    doubao_tts_access_token: str = Field(default="")
    doubao_tts_resource_id: str = Field(default="seed-tts-2.0")  
    doubao_tts_voice: str = Field(default="zh_female_vv_uranus_bigtts")  
    doubao_tts_url: str = Field(default="wss://openspeech.bytedance.com/api/v3/tts/unidirectional/stream")  # TTS WebSocket 接口地址
    audio_volume: float = Field(default=1.0, ge=0.1, le=1.0)  # 全局统一音量 (0.1-1.0): 同时控制 TTS 语音与音乐播放的输出电平

    # 火山引擎 (豆包) ASR 语音识别配置 (V3 WebSocket API)
    enable_doubao_asr: bool = Field(default=True)  # 是否启用豆包 ASR
    doubao_asr_api_key: str = Field(default="")  # 流式语音识别 2.0 单头鉴权 Key；留空则复用 doubao_tts_api_key
    doubao_asr_appid: str = Field(default="")  # 语音技术 App ID（双头鉴权回退用）
    doubao_asr_token: str = Field(default="")  # 语音技术 Access Token（双头鉴权回退用）
    doubao_asr_cluster: str = Field(default="volc.seedasr.sauc.duration")
    doubao_asr_url: str = Field(default="wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async")
    doubao_asr_enable_nonstream: bool = Field(default=True)
    doubao_asr_end_window_size: int = Field(default=600)
    # 留空使用默认中英混合；指定语言只适用于 bigmodel_nostream 且关闭二遍识别。
    doubao_asr_language: str = Field(default="")
    
    # 本地 ASR 配置
    local_asr_model: str = Field(default="bilingual")  # "bilingual" (中英双语) 或 "english" (纯英文)
    silence_cutoff_len: float = Field(default=1.5)      # 能量法 VAD 静音强制截止时长（秒）

    # 学生学段配置: primary (3-6年级小学生) 或 junior_high (7-9年级初中生)
    student_stage: Literal["primary", "junior_high"] = Field(default="primary")

    # 华为云 RDS for MySQL（T2/T4 共用同一实例，对应 .env 的 DEVICE_DB_*）
    device_db_host: str = Field(default="")
    device_db_port: int = Field(default=3306, ge=1, le=65535)
    device_db_user: str = Field(default="")
    device_db_password: str = Field(default="")
    device_db_name: str = Field(default="")

    # 存储后端：json（默认，本地文件）/ mysql（华为云 RDS）
    storage_backend: Literal["json", "mysql"] = Field(default="json")

    # 华为云 DCS for Redis（在线会话与 alarm revision）
    redis_host: str = Field(default="")
    redis_port: int = Field(default=6379, ge=1, le=65535)
    redis_password: str = Field(default="")
    redis_db: int = Field(default=0, ge=0)

    # API 服务相关配置
    api_host: str = Field(default="0.0.0.0")  # API 服务监听地址
    api_port: int = Field(default=8111, ge=1, le=65535)  # API 服务监听端口
    api_key: Optional[str] = Field(default=None)  # API 访问密钥
    require_auth: bool = Field(default=False)  # 是否需要认证

    # WebSocket 音频服务配置（对接 xiaozhi-esp32 端侧）
    ws_host: str = Field(default="0.0.0.0")  # WebSocket 监听地址
    ws_port: int = Field(default=8000, ge=1, le=65535)  # WebSocket 监听端口

    # 对外 HTTP 接口层（8111：设备开机 OTA 取配置 + 小程序/家长端数据面）
    api_host: str = Field(default="0.0.0.0")  # API 服务监听地址
    api_port: int = Field(default=8111, ge=1, le=65535)  # API 服务监听端口
    tts_output_sample_rate: int = Field(default=16000)  # 下行 Opus 采样率（与 TTS 输出一致）
    opus_frame_duration_ms: int = Field(default=60)  # Opus 帧时长（毫秒）
    upstream_sample_rate: int = Field(default=16000)  # 上行 Opus 采样率（端侧固定 16kHz）

    # 接口安全防护（WS 入口 + OTA 入口）
    allow_dev_login: bool = Field(default=False)
    device_allow_insecure_transport: bool = Field(default=False)
    ws_auth_token: str = Field(default="")  # WS 握手鉴权 token（由 OTA 下发给设备；空=不校验）
    ws_max_connections: int = Field(default=100, ge=1)  # 全局最大并发 WS 连接数
    ws_auth_max_fails: int = Field(default=5, ge=1)  # 同一 IP 连续认证失败次数上限
    ws_auth_ban_seconds: int = Field(default=1800, ge=1)  # 触发封禁后的封禁时长（秒）

    # 小老师学习会话（study.start / answer / feedback）
    study_timeout_sec: float = Field(default=5.0, ge=1.0, le=60.0)  # 每档提示前的等待秒数
    study_reward_show_sec: float = Field(default=3.0, ge=0.0, le=10.0)  # 答对后奖励态停留秒数

    # 故事化学习（新词先讲故事，讲完自动接小老师考这几个词）
    story_enabled: bool = Field(default=True)  # 关掉则整轮都走小老师（旧行为）
    story_echo_sec: float = Field(default=2.5, ge=1.0, le=10.0)  # 揭晓词卡后的跟读等待秒数
    story_llm_timeout_sec: float = Field(default=12.0, ge=3.0, le=60.0)  # 剧本生成超时，超时走模板
    story_use_llm: bool = Field(default=False)  # 演示默认使用情境剧本，立即开场且不消耗生成额度
    # 互动提问：故事讲到词时小布先"卡壳"，让孩子当小老师把词教给它，再揭晓词卡。
    # 关掉则退化为"直接揭晓 + 跟读"（旧节奏，适合演示兜底）。
    story_interactive: bool = Field(default=True)
    story_ask_sec: float = Field(default=4.5, ge=1.0, le=15.0)  # 卡壳求助后等孩子回答的秒数
    # 故事与练习保持同一个小布音色，家长端的选择优先；语速可按场景调整。
    story_tts_voice: str = Field(default="")  # 留空时故事和小老师都跟随家长端所选音色
    story_speech_rate: int = Field(default=-8, ge=-50, le=100)   # 故事语速（负值偏慢，更像聊天）
    story_word_speech_rate: int = Field(default=-20, ge=-50, le=100)  # 词卡读音再慢一点，方便跟读

    # OTA 接口防护与固件升级
    ota_rate_limit_per_minute: int = Field(default=12, ge=1)  # OTA 接口单 IP 每分钟最大请求数
    ota_firmware_version: str = Field(default="")  # 推送的固件版本号（空=不提供固件升级）
    ota_firmware_url: str = Field(default="")  # 升级包下载地址（空=自动拼接）
    ota_firmware_force: int = Field(default=0, ge=0, le=1)  # 1=强制设备升级（即使版本相同）
    ota_firmware_dir: str = Field(default="firmware")  # 升级包存放目录

    # 家长端小程序登录（微信 code2session）
    wx_appid: str = Field(default="")  # 小程序 AppID；为空则走开发登录（不请求微信）
    wx_appsecret: str = Field(default="")  # 小程序 AppSecret
    wx_api_base: str = Field(default="https://api.weixin.qq.com")
    parent_token_ttl_sec: int = Field(default=7 * 24 * 3600, ge=300)  # 访问令牌有效期
    parent_refresh_ttl_sec: int = Field(default=30 * 24 * 3600, ge=3600)  # 刷新令牌有效期

    # 家长端接口防护
    parent_rate_limit_per_minute: int = Field(default=120, ge=1)  # 家长端接口单 IP 每分钟最大请求数
    parent_audit_log: int = Field(default=1, ge=0, le=1)  # 1=写家长端审计日志（data/parent/audit.log）

    @property
    def effective_asr_api_key(self) -> str:
        """ASR 单头鉴权 Key：显式配置优先，未配置时复用 TTS 的同一把 Key（同账号）。"""
        return self.doubao_asr_api_key or self.doubao_tts_api_key

def get_effective_llm_config(settings: Settings, provider: Optional[str] = None) -> tuple[str, str, str]:
    """根据 provider 返回有效的 LLM 配置
    
    Args:
        settings: 全局配置对象
        provider: LLM 供应商名称，默认使用 settings.llm_provider
        
    Returns:
        tuple: (api_key, api_base, model) 三元组
    """
    provider = provider or settings.llm_provider

    # 从配置动态构建供应商基础地址与默认模型映射
    base_url_map = {
        "openai": settings.openai_base_url,
        "deepseek": settings.deepseek_base_url,
        "kimi": settings.kimi_base_url,
        "doubao": settings.doubao_base_url,
        "qwen": settings.qwen_base_url,
        "maas": settings.maas_base_url,
    }
    default_model_map = {
        "openai": settings.openai_default_model,
        "deepseek": settings.deepseek_default_model,
        "kimi": settings.kimi_default_model,
        "doubao": settings.doubao_default_model,
        "qwen": settings.qwen_default_model,
        "maas": settings.maas_default_model,
    }

    # 获取 API 基础地址，如果没有自定义地址则使用对应供应商默认值
    base = settings.openai_api_base or base_url_map.get(provider, base_url_map["doubao"])
    # 获取模型名称，如果没有自定义模型则使用对应供应商默认值
    model = (settings.llm_model or "").strip() or default_model_map.get(provider, default_model_map["doubao"])
    # 建立供应商到 API Key 的映射
    key_map = {
        "openai": settings.openai_api_key,
        "deepseek": settings.deepseek_api_key,
        "kimi": settings.moonshot_api_key,
        "doubao": settings.doubao_api_key,
        "qwen": settings.dashscope_api_key,
        "maas": settings.maas_api_key,
    }
    api_key = key_map.get(provider) or settings.openai_api_key
    return api_key or "", base, model

@lru_cache
def get_settings() -> Settings:
    """获取全局配置单例
    
    使用 lru_cache 缓存配置对象，避免重复读取 .env 文件。
    """
    return Settings()
