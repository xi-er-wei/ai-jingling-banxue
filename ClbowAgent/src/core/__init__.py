"""Core 模块：LLM 初始化、配置管理

此模块提供系统核心功能：
- 配置管理：通过 Settings 类管理所有配置项
- LLM 初始化：获取自定义极简 HTTP 客户端 DoubaoClient 实例 (支持 Context Caching)
"""
from .config import get_settings, Settings, get_effective_llm_config
from .llm import get_llm, get_chat_model
__all__ = ["get_settings", "Settings", "get_llm", "get_chat_model", "get_effective_llm_config"]
