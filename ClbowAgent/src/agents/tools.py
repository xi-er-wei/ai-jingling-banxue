import datetime
import requests
from langchain_core.tools import tool
import os

from .knowledge_base import kb_instance

@tool
def get_current_date() -> str:
    """获取当前的日期和时间，或者今天几号等相关日期问题。大模型无法知道当前日期，如果用户询问日期，必须调用此工具。"""
    now = datetime.datetime.now()
    return now.strftime("%Y年%m月%d日 %H:%M:%S")

@tool
def get_weather(city: str) -> str:
    """获取指定城市的天气情况。大模型无法知道实时的天气，如果用户询问天气，必须调用此工具。"""
    try:
        url = f"https://wttr.in/{city}?format=%C+%t&m&lang=zh-cn"
        response = requests.get(url, timeout=5)
        if response.status_code == 200:
            return f"{city}当前天气: {response.text}"
        return f"获取{city}天气失败，状态码: {response.status_code}"
    except Exception as e:
        return f"获取天气服务异常: {str(e)}"


@tool
def search_knowledge(query: str) -> str:
    """当且仅当用户询问英语课程知识、课本词汇列表、背诵句型统计、语法要点、风俗习惯或教材原文等英语学习内容时，调用此工具进行本地知识库检索 (RAG)。
    【重要指令】：本工具已被严格限制为仅支持小学和初中（三年级至九年级）英语知识检索。调用此工具时，请确保查询词中包含明确的年级（如“七年级单词统计”、“九年级”等），以便精确过滤检索。
    为了避免实时语音对话系统的语音播报过长，调用此工具后，您【必须】将检索结果高度精简，最终回答总结压缩在 100 个字以内！切忌长篇大论。
    
    Args:
        query: 用户的检索关键词、特定语法点，或者包含年级信息的统计请求（如“七年级场景单词统计”）
    """
    return kb_instance.retrieve(query)

# 动态加载基于 Markdown 的声明式 Skills
from .skill_loader import load_skills_from_dir
skills_dir = os.path.join(os.path.dirname(__file__), "skills")
dynamic_skills = load_skills_from_dir(skills_dir)

# 导出工具列表供 LLM 绑定（将原生 Tool 和动态 Skill 合并）
tools_list = [
    get_current_date, 
    get_weather, 
    search_knowledge, 
    *dynamic_skills
]

# 导出工具映射，方便在代码中按名称调用
tool_map = {
    "get_current_date": get_current_date,
    "get_weather": get_weather,
    "search_knowledge": search_knowledge,
    **{skill.name: skill for skill in dynamic_skills}
}
