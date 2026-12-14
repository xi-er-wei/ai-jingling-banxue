"""
聊天 Agent

负责处理闲聊和问答，使用极简的列表字典来管理对话记忆。
新增了 MCP 服务（工具调用）支持。
"""
import json
from typing import Optional, Generator
from ..core.llm import get_llm
from .prompts import CHAT_SYSTEM_PROMPT, PRIMARY_SCHOOL_PROMPT, JUNIOR_HIGH_PROMPT
from .tools import tools_list, tool_map

class ChatAgent:
    """聊天 Agent：直接调用 LLM 的精简实现
    
    支持轻量级的字典列表格式记忆，并支持 MCP 工具调用。
    """
    
    def __init__(self, llm=None, max_history_turns: int = 10, system_prompt: Optional[str] = None):
        """
        初始化聊天 Agent
        
        Args:
            llm: 可选的 LangChain LLM 实例
            max_history_turns: 记录对话历史的最大轮数（一轮包含一次用户和一次AI的回复）
            system_prompt: 可选的系统提示词，如果为 None 则根据配置自动加载
        """
        self._base_llm = llm or get_llm()
        # 绑定 MCP 工具
        self._llm = self._base_llm.bind_tools(tools_list)
        
        self.max_history_turns = max_history_turns
        
        # 如果没有传递 system_prompt，则根据配置中的学段加载对应提示词
        if not system_prompt:
            from ..core.config import get_settings
            settings = get_settings()
            if settings.student_stage == "junior_high":
                system_prompt = JUNIOR_HIGH_PROMPT
            else:
                system_prompt = PRIMARY_SCHOOL_PROMPT
        
        # 初始化 messages 列表，首条永远是 system prompt
        self.messages = [
           {"role": "system", "content": system_prompt}
        ]
        
    def _trim_history(self):
        """修剪对话历史，保留最近的对话，确保除系统提示词外的记忆不超过 2000 字节"""
        if len(self.messages) <= 1:
            return
            
        system_prompt = self.messages[0]
        history = self.messages[1:]
        
        while history:
            # 计算当前历史记忆的字节数
            history_bytes = len(json.dumps(history, ensure_ascii=False).encode('utf-8'))
            if history_bytes <= 2000:
                break
                
            # 如果超出 2000 字节，移除最早的一条消息
            history.pop(0)
            
            # 为了保证上下文结构完整（防止出现没有 user 的孤立 assistant 回复或孤立的 tool 结果报错），
            # 只要切除了一条，就把紧跟在后面、不属于新一轮对话起点的残余消息也切掉，直到碰到下一个 'user'
            while history and history[0].get("role") != "user":
                history.pop(0)
                
        self.messages = [system_prompt] + history

    def invoke(self, user_input: str) -> str:
        """同步处理用户输入
        
        Args:
            user_input: 用户输入的文本
            
        Returns:
            str: AI 的回复内容
        """
        self.messages.append({"role": "user", "content": user_input})
        
        # 打印提示词总长度
        prompt_bytes = len(json.dumps(self.messages, ensure_ascii=False).encode('utf-8'))
        print(f"[LLM] 当前发送提示词总长度 (含记忆与默认提示词): {prompt_bytes} 字节")
        
        # 第一次请求
        result = self._llm.invoke(self.messages)
        
        # 检查是否需要调用工具
        if hasattr(result, "tool_calls") and result.tool_calls:
            # 将模型的工具调用请求放入历史记录
            # 使用标准的 OpenAI 字典格式
            self.messages.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc["args"])
                        }
                    }
                    for tc in result.tool_calls
                ]
            })
            
            # 执行工具并将结果加入历史记录
            for tc in result.tool_calls:
                tool_name = tc["name"]
                tool_args = tc["args"]
                tool_call_id = tc["id"]
                
                if tool_name in tool_map:
                    try:
                        tool_result = tool_map[tool_name].invoke(tool_args)
                    except Exception as e:
                        tool_result = f"Error: {str(e)}"
                else:
                    tool_result = f"Error: Tool {tool_name} not found."
                    
                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "name": tool_name,
                    "content": str(tool_result)
                })
                
            # 工具执行完毕后，进行第二次请求获取最终回答
            prompt_bytes = len(json.dumps(self.messages, ensure_ascii=False).encode('utf-8'))
            print(f"[LLM] 工具调用后发送提示词总长度: {prompt_bytes} 字节")
            final_result = self._llm.invoke(self.messages)
            reply = final_result.content if hasattr(final_result, "content") else str(final_result)
        else:
            # 如果没有工具调用，直接作为回答
            reply = result.content if hasattr(result, "content") else str(result)
            
        self.messages.append({"role": "assistant", "content": reply})
        self._trim_history()
        
        return reply

    def stream(self, user_input: str) -> Generator[str, None, None]:
        """流式处理用户输入
        
        Args:
            user_input: 用户输入的文本
            
        Yields:
            str: AI 回复的流式片段
        """
        self.messages.append({"role": "user", "content": user_input})
        
        full_reply = ""
        tool_call_chunks = []
        is_tool_call = False
        
        # 打印提示词总长度
        prompt_bytes = len(json.dumps(self.messages, ensure_ascii=False).encode('utf-8'))
        print(f"[LLM] 当前发送提示词总长度 (含记忆与默认提示词): {prompt_bytes} 字节")
        
        # 第一次流式请求
        for chunk in self._llm.stream(self.messages):
            # 判断是否包含工具调用（LangChain 会在 chunk 的 tool_call_chunks 中体现）
            if hasattr(chunk, "tool_call_chunks") and chunk.tool_call_chunks:
                is_tool_call = True
                tool_call_chunks.append(chunk)
                continue
                
            token = chunk.content if hasattr(chunk, "content") else str(chunk)
            if token and not is_tool_call:
                full_reply += token
                yield token
                
        # 如果没有触发工具，直接保存对话并返回
        if not is_tool_call:
            self.messages.append({"role": "assistant", "content": full_reply})
            self._trim_history()
            return
            
        # ==========================================
        # 触发了工具调用 (MCP 服务)
        # ==========================================
        # 合并所有 chunk，得到完整的 AIMessage
        ai_msg = tool_call_chunks[0]
        for chunk in tool_call_chunks[1:]:
            ai_msg += chunk
            
        # 1. 记录 AI 的调用请求
        self.messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {
                        "name": tc["name"],
                        "arguments": json.dumps(tc["args"])
                    }
                }
                for tc in ai_msg.tool_calls
            ]
        })
        
        # 2. 本地执行所有请求的工具
        skip_second_llm_call = False
        final_reply = ""
        
        for tc in ai_msg.tool_calls:
            tool_name = tc["name"]
            tool_args = tc["args"]
            tool_call_id = tc["id"]
            
            # 由于后端大模型需要时间推理，且工具执行很快，可以在控制台打印一下让开发者感知
            print(f"\n[MCP 系统] 正在调用服务: {tool_name}({tool_args})...")
            
            if tool_name in tool_map:
                try:
                    tool_result = tool_map[tool_name].invoke(tool_args)
                    
                    # 如果是特殊指令（如播放音乐），向前端 yield 隐藏控制字符
                    try:
                        res_dict = json.loads(str(tool_result))
                        if res_dict.get("action") == "play_music":
                            # 播放失败时 skills 返回的 JSON 不含 audio_file，必须容错：
                            # 原来直接取 res_dict['audio_file'] 会抛 KeyError 被下面的 except 吞掉，
                            # 于是既不播报、又落到"第二次 LLM 请求"那条链路。
                            audio_file = res_dict.get("audio_file") or ""
                            if audio_file:
                                yield f"[ACTION:PLAY_MUSIC:{audio_file}]"
                            
                            # 强制接管回复，避免大模型二次创作产生废话或幻觉
                            override_msg = res_dict.get("message", "")
                            if override_msg:
                                # 加上句号确保触发外层的 TTS 句子级断句逻辑
                                yield override_msg + "。"
                                final_reply += override_msg + "。"
                                skip_second_llm_call = True
                    except:
                        pass
                        
                except Exception as e:
                    tool_result = f"Error: {str(e)}"
            else:
                tool_result = f"Error: Tool {tool_name} not found."
                
            # 记录工具的返回结果
            self.messages.append({
                "role": "tool",
                "tool_call_id": tool_call_id,
                "name": tool_name,
                "content": str(tool_result)
            })
            
        # 3. 携带着工具获取到的客观数据，发起第二次大模型对话，开始回复用户
        if not skip_second_llm_call:
            prompt_bytes = len(json.dumps(self.messages, ensure_ascii=False).encode('utf-8'))
            print(f"[LLM] 工具调用后发送提示词总长度: {prompt_bytes} 字节")
            for chunk in self._llm.stream(self.messages):
                token = chunk.content if hasattr(chunk, "content") else str(chunk)
                if token:
                    final_reply += token
                    yield token
                
        # 记录最终回复
        self.messages.append({"role": "assistant", "content": final_reply})
        self._trim_history()

def create_chat_agent(**kwargs) -> ChatAgent:
    """创建聊天 Agent 的工厂函数"""
    return ChatAgent(**kwargs)
