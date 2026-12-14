"""Agents 模块：智能体定义

此模块包含系统中所有的 Agent 实现：
- ChatAgent: 聊天 Agent，负责处理对话和问答

工厂函数：
- create_chat_agent: 创建聊天 Agent
"""
from .factory import (
    create_chat_agent,
)
from .chat_agent import ChatAgent

__all__ = [
    "create_chat_agent",
    "ChatAgent",
]
