"""Agent 工厂函数

提供创建聊天 Agent 实例的工厂函数。
"""
from typing import Optional
from .chat_agent import ChatAgent

def create_chat_agent(llm=None, system_prompt: Optional[str] = None) -> ChatAgent:
    """创建聊天 Agent
    
    Args:
        llm: 可选的 LLM 实例
        system_prompt: 可选的系统提示词
        
    Returns:
        ChatAgent: 聊天 Agent 实例
    """
    return ChatAgent(llm=llm, system_prompt=system_prompt)
