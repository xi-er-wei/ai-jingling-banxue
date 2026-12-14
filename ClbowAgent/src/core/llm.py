"""LLM 模块：自定义极简 HTTP 客户端

本模块提供以下功能：
- DoubaoClient：自定义大模型客户端，支持：
  1. 上下文缓存（Context Caching）API。
  2. 流式（Streaming）和同步对话。
  3. 基于 OpenAI 协议标准的工具调用（Tool Calls）。
  4. 连接池优化与自动重试/缓存失效降级逻辑。
- get_llm: 获取配置好的 DoubaoClient 实例
- get_chat_model: get_llm 的别名
"""
import os
import json
import httpx
import time
import hashlib
from functools import lru_cache
from typing import Optional, List, Dict, Any, Generator, Union

# 本地缓存文件，用于在服务重启后持久化保存 context_id
CACHE_FILE = os.path.join(os.path.dirname(__file__), ".context_cache.json")

class DoubaoMessageChunk:
    """流式数据分片包装类，兼容 LangChain 的流式拼接操作"""
    def __init__(self, content: str = "", tool_calls: Optional[List[Dict[str, Any]]] = None, tool_call_chunks: Optional[List[Any]] = None):
        self.content = content
        self.tool_calls = tool_calls or []
        self.tool_call_chunks = tool_call_chunks or []

    def __add__(self, other):
        """支持加号运算符，用于在 Agent 循环中累加流式分片"""
        merged_content = self.content + getattr(other, "content", "")
        
        # 归并所有的 tool_call_chunks 并更新其参数字符串
        merged_chunks = list(self.tool_call_chunks)
        for other_chunk in getattr(other, "tool_call_chunks", []):
            idx = other_chunk.get("index")
            existing = next((c for c in merged_chunks if c.get("index") == idx), None)
            if existing:
                if "id" in other_chunk:
                    existing["id"] = other_chunk["id"]
                if "name" in other_chunk:
                    existing["name"] = other_chunk["name"]
                if "arguments" in other_chunk:
                    existing["arguments"] = existing.get("arguments", "") + other_chunk["arguments"]
            else:
                merged_chunks.append(other_chunk)
                
        # 从 chunk 列表重新构造成熟的 tool_calls
        merged_tool_calls = []
        for chunk in merged_chunks:
            args_str = chunk.get("arguments", "")
            try:
                args = json.loads(args_str) if args_str else {}
            except Exception:
                args = {}
            merged_tool_calls.append({
                "id": chunk.get("id", ""),
                "name": chunk.get("name", ""),
                "args": args
            })
            
        return DoubaoMessageChunk(
            content=merged_content,
            tool_calls=merged_tool_calls,
            tool_call_chunks=merged_chunks
        )

    def __str__(self):
        return self.content

class InvokeResult:
    """同步调用返回结果类，提供 content 和 tool_calls 属性"""
    def __init__(self, content: str, tool_calls: Optional[List[Dict[str, Any]]] = None):
        self.content = content
        self.tool_calls = tool_calls or []

def convert_tool(t) -> Dict[str, Any]:
    """将 LangChain Tool 定义转换为 OpenAI 标准工具格式"""
    name = getattr(t, "name", t.__name__ if hasattr(t, "__name__") else str(t))
    description = getattr(t, "description", t.__doc__ or "")
    
    properties = {}
    required = []
    
    schema = None
    if hasattr(t, "args_schema") and t.args_schema:
        if hasattr(t.args_schema, "model_json_schema"):
            try:
                schema = t.args_schema.model_json_schema()
            except Exception:
                pass
        if not schema and hasattr(t.args_schema, "schema"):
            try:
                schema = t.args_schema.schema()
            except Exception:
                pass
                
    if schema:
        raw_properties = schema.get("properties", {})
        for k, v in raw_properties.items():
            prop = {"type": v.get("type", "string")}
            if "description" in v:
                prop["description"] = v["description"]
            properties[k] = prop
        required = schema.get("required", [])
    else:
        args = getattr(t, "args", {})
        for k, v in args.items():
            properties[k] = {
                "type": v.get("type", "string"),
                "description": v.get("description", "")
            }
            required.append(k)
            
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required
            }
        }
    }

def convert_messages(messages: List[Union[Dict[str, Any], Any]]) -> List[Dict[str, Any]]:
    """将包含 LangChain Message 的列表统一转换为极简的 dict 列表"""
    converted = []
    for msg in messages:
        if isinstance(msg, dict):
            converted.append(msg)
        elif hasattr(msg, "type"):
            role = "user"
            if msg.type == "system":
                role = "system"
            elif msg.type == "ai":
                role = "assistant"
            elif msg.type == "tool":
                role = "tool"
            
            item = {"role": role, "content": msg.content}
            if hasattr(msg, "tool_calls") and msg.tool_calls:
                item["tool_calls"] = msg.tool_calls
            if role == "tool" and hasattr(msg, "tool_call_id"):
                item["tool_call_id"] = msg.tool_call_id
            converted.append(item)
        else:
            converted.append(msg)
    return converted

class DoubaoClient:
    """火山引擎豆包专用的极简 HTTP 客户端"""
    def __init__(self, api_key: str, api_base: str, model: str, temperature: float = 0.7):
        self.api_key = api_key
        self.api_base = api_base.rstrip('/')
        self.model = model
        self.temperature = temperature
        self.bound_tools = None
        
        # 优化 HTTP 连接，配置连接池限制及超时机制，确保极致响应速度
        _ipv4_transport = httpx.HTTPTransport(local_address="0.0.0.0")
        self._http_client_proxy = httpx.Client(
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20, keepalive_expiry=120.0),
            timeout=httpx.Timeout(connect=5.0, read=30.0, write=5.0, pool=5.0),
            trust_env=True,
            transport=_ipv4_transport
        )
        self._http_client_direct = httpx.Client(
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20, keepalive_expiry=120.0),
            timeout=httpx.Timeout(connect=5.0, read=30.0, write=5.0, pool=5.0),
            trust_env=False,
            transport=_ipv4_transport
        )
        
        self.context_cache = self._load_context_cache()

    def _load_context_cache(self) -> Dict[str, Any]:
        if os.path.exists(CACHE_FILE):
            try:
                with open(CACHE_FILE, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def _save_context_cache(self):
        try:
            with open(CACHE_FILE, 'w', encoding='utf-8') as f:
                json.dump(self.context_cache, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _get_context_id(self, system_prompt: str) -> Optional[str]:
        """根据 model 与 system prompt 生成哈希并从本地/服务端获取有效的 context_id"""
        key = hashlib.md5(f"{self.model}:{system_prompt}".encode('utf-8')).hexdigest()
        
        cache_info = self.context_cache.get(key)
        if cache_info:
            # 校验缓存是否还在 TTL 范围之内
            if time.time() - cache_info.get("timestamp", 0) < cache_info.get("ttl", 3600) - 60:
                return cache_info.get("context_id")
        
        # 创建新的 System Prompt 缓存
        print(f"[Doubao Caching] 未检测到有效的 System Prompt 缓存，正在为模型 {self.model} 创建新缓存...")
        context_id = self._create_context(system_prompt)
        if context_id:
            self.context_cache[key] = {
                "context_id": context_id,
                "timestamp": time.time(),
                "ttl": 3600
            }
            self._save_context_cache()
            print(f"[Doubao Caching] 上下文缓存创建成功，ID: {context_id}")
            return context_id
        return None

    def _create_context(self, system_prompt: str, use_proxy: bool = True) -> Optional[str]:
        """发起 HTTP 请求，将静态 System Prompt 缓存至豆包服务器"""
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }
        url = f"{self.api_base}/context/create"
        payload = {
            "model": self.model,
            "mode": "common_prefix",
            "messages": [
                {"role": "system", "content": system_prompt}
            ],
            "ttl": 3600
        }
        client = self._http_client_proxy if use_proxy else self._http_client_direct
        try:
            resp = client.post(url, headers=headers, json=payload)
            if resp.status_code == 200:
                return resp.json().get("id")
            else:
                print(f"[Doubao Caching] 创建缓存失败: HTTP {resp.status_code} - {resp.text}")
        except Exception as e:
            err_str = str(e).lower()
            if use_proxy and any(x in err_str for x in ["ssl", "eof", "connection", "reset", "connector"]):
                print(f"[Doubao Caching] 创建缓存检测到 SSL/连接异常，正在尝试直连模式...")
                return self._create_context(system_prompt, use_proxy=False)
            
            import os
            if "ANTIGRAVITY_AGENT" in os.environ and self.api_base.startswith("https://") and any(x in err_str for x in ["ssl", "eof", "connection", "reset", "connector"]):
                print(f"[Doubao Caching] 本地沙箱环境检测：自动降级为 HTTP...")
                self.api_base = self.api_base.replace("https://", "http://", 1)
                return self._create_context(system_prompt, use_proxy=use_proxy)
            print(f"[Doubao Caching] 创建缓存请求网络异常: {str(e)}")
        return None

    @staticmethod
    def _report_usage(usage: Optional[Dict[str, Any]]) -> None:
        """打印单次请求的 token 用量，重点看 cached_tokens（隐式缓存命中量）。"""
        if not usage:
            return
        prompt = usage.get("prompt_tokens") or 0
        details = usage.get("prompt_tokens_details") or {}
        cached = usage.get("cached_tokens")
        if cached is None:
            cached = details.get("cached_tokens", 0)
        completion = usage.get("completion_tokens") or 0
        ratio = (cached / prompt * 100.0) if prompt else 0.0
        print(f"[LLM Usage] prompt={prompt} cached={cached}({ratio:.1f}%) completion={completion}")

    def _request_completions(
        self, 
        messages: List[Dict[str, Any]], 
        stream: bool = False, 
        tools: Optional[List[Dict[str, Any]]] = None,
        use_cache: bool = True,
        use_proxy: bool = True
    ) -> Any:
        """核心方法：发送聊天请求。自动识别缓存并提供过期重新创建的鲁棒逻辑"""
        system_prompt = None
        other_messages = []
        for msg in messages:
            if msg.get("role") == "system":
                system_prompt = msg.get("content")
            else:
                other_messages.append(msg)
                
        context_id = None
        # 必须是接入点模型（火山引擎的 Endpoint ID 均以 ep- 开头）才开启显式上下文缓存
        if use_cache and system_prompt and self.model.startswith("ep-"):
            context_id = self._get_context_id(system_prompt)

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }
        
        if context_id:
            url = f"{self.api_base}/context/chat/completions"
            payload = {
                "model": self.model,
                "context_id": context_id,
                "messages": other_messages,
                "temperature": self.temperature,
                "stream": stream
            }
        else:
            url = f"{self.api_base}/chat/completions"
            payload = {
                "model": self.model,
                "messages": messages,
                "temperature": self.temperature,
                "stream": stream
            }
            
        if tools:
            payload["tools"] = tools

        if self.model.startswith("doubao-seed"):
            payload["thinking"] = {"type": "disabled"}

        if stream and "volces.com" in self.api_base:
            # 让流式响应最后一帧带上 usage，否则看不到 cached_tokens
            # （seed-2.0 及之后系列的隐式缓存自动开启，命中量只能从 usage 读）
            payload["stream_options"] = {"include_usage": True}

        client = self._http_client_proxy if use_proxy else self._http_client_direct
        try:
            if stream:
                request = client.build_request("POST", url, headers=headers, json=payload)
                response = client.send(request, stream=True)
                
                # 如果遇到 400 且用了 context_id，说明服务端可能将此缓存过期或清理，需要立即重建缓存并重试
                if response.status_code == 400 and context_id:
                    print(f"[Doubao Caching] Context ID {context_id} 被判定为过期或不存在，清除并进行重试...")
                    response.close()
                    key = hashlib.md5(f"{self.model}:{system_prompt}".encode('utf-8')).hexdigest()
                    if key in self.context_cache:
                        del self.context_cache[key]
                        self._save_context_cache()
                    # 重新尝试调用
                    return self._request_completions(messages, stream=stream, tools=tools, use_cache=True, use_proxy=use_proxy)
                
                response.raise_for_status()
                return response
            else:
                resp = client.post(url, headers=headers, json=payload)
                
                # 如果遇到 400 且用了 context_id，说明服务端可能将此缓存过期或清理，需要立即重建缓存并重试
                if resp.status_code == 400 and context_id:
                    print(f"[Doubao Caching] Context ID {context_id} 被判定为过期或不存在，清除并进行重试...")
                    key = hashlib.md5(f"{self.model}:{system_prompt}".encode('utf-8')).hexdigest()
                    if key in self.context_cache:
                        del self.context_cache[key]
                        self._save_context_cache()
                    return self._request_completions(messages, stream=stream, tools=tools, use_cache=True, use_proxy=use_proxy)
                    
                resp.raise_for_status()
                result = resp.json()
                self._report_usage(result.get("usage"))
                return result
        except Exception as e:
            err_str = str(e).lower()
            if use_proxy and any(x in err_str for x in ["ssl", "eof", "connection", "reset", "connector"]):
                print(f"[DoubaoClient] 聊天请求检测到 SSL/连接异常，正在尝试直连模式...")
                return self._request_completions(messages, stream=stream, tools=tools, use_cache=use_cache, use_proxy=False)
                
            import os
            if "ANTIGRAVITY_AGENT" in os.environ and self.api_base.startswith("https://") and any(x in err_str for x in ["ssl", "eof", "connection", "reset", "connector"]):
                print(f"[DoubaoClient] 本地沙箱环境检测：自动降级为 HTTP...")
                self.api_base = self.api_base.replace("https://", "http://", 1)
                return self._request_completions(messages, stream=stream, tools=tools, use_cache=use_cache, use_proxy=use_proxy)
                
            # 如因缓存导致其他异常，执行降级策略（直接进行普通无缓存 of Completions）
            if context_id:
                print(f"[Doubao Caching] 请求时网络或接口异常: {str(e)}，已降级为普通 Chat Completions...")
                return self._request_completions(messages, stream=stream, tools=tools, use_cache=False, use_proxy=use_proxy)
            raise e

    def bind_tools(self, tools: List[Any]) -> 'DoubaoClient':
        self.bound_tools = tools
        return self

    def invoke(self, messages: List[Union[Dict[str, Any], Any]], tools: Optional[List[Dict[str, Any]]] = None) -> InvokeResult:
        converted_msgs = convert_messages(messages)
        tools_to_use = tools if tools is not None else self.bound_tools
        
        converted_tools = None
        if tools_to_use:
            converted_tools = [convert_tool(t) for t in tools_to_use]
            
        res_json = self._request_completions(converted_msgs, stream=False, tools=converted_tools)
        
        choice = res_json.get("choices", [{}])[0]
        message = choice.get("message", {})
        content = message.get("content", "")
        
        tool_calls = []
        raw_tool_calls = message.get("tool_calls", [])
        for tc in raw_tool_calls:
            func = tc.get("function", {})
            args_str = func.get("arguments", "{}")
            try:
                args = json.loads(args_str)
            except Exception:
                args = {}
            tool_calls.append({
                "id": tc.get("id", ""),
                "name": func.get("name", ""),
                "args": args
            })
            
        return InvokeResult(content=content, tool_calls=tool_calls)

    def stream(self, messages: List[Union[Dict[str, Any], Any]], tools: Optional[List[Dict[str, Any]]] = None) -> Generator[DoubaoMessageChunk, None, None]:
        converted_msgs = convert_messages(messages)
        tools_to_use = tools if tools is not None else self.bound_tools
        
        converted_tools = None
        if tools_to_use:
            converted_tools = [convert_tool(t) for t in tools_to_use]
            
        response = self._request_completions(converted_msgs, stream=True, tools=converted_tools)

        usage = None
        try:
            for line in response.iter_lines():
                if not line:
                    continue
                if line.startswith("data: "):
                    data_str = line[6:]
                    if data_str == "[DONE]":
                        break
                    try:
                        data = json.loads(data_str)
                        if data.get("usage"):
                            usage = data["usage"]  # 开了 include_usage 后只有最后一帧带 usage
                        choices = data.get("choices", [])
                        if not choices:
                            continue
                        delta = choices[0].get("delta", {})
                        
                        content = delta.get("content", "")
                        
                        tool_call_chunks = []
                        raw_tool_calls = delta.get("tool_calls", [])
                        for tc in raw_tool_calls:
                            chunk_item = {"index": tc.get("index", 0)}
                            if "id" in tc:
                                chunk_item["id"] = tc["id"]
                            func = tc.get("function", {})
                            if "name" in func:
                                chunk_item["name"] = func["name"]
                            if "arguments" in func:
                                chunk_item["arguments"] = func["arguments"]
                            tool_call_chunks.append(chunk_item)
                            
                        if content or tool_call_chunks:
                            yield DoubaoMessageChunk(
                                content=content,
                                tool_call_chunks=tool_call_chunks if tool_call_chunks else None
                            )
                    except Exception as e:
                        print(f"[Doubao Stream Parse Error] {str(e)} for line: {line}")
        finally:
            response.close()
            self._report_usage(usage)

@lru_cache
def get_llm(provider: Optional[str] = None, temperature: Optional[float] = None, model: Optional[str] = None) -> DoubaoClient:
    from .config import get_effective_llm_config, get_settings
    settings = get_settings()
    api_key, api_base, default_model = get_effective_llm_config(settings, provider)
    
    return DoubaoClient(
        api_key=api_key,
        api_base=api_base,
        model=model or default_model,
        temperature=temperature if temperature is not None else settings.llm_temperature
    )

def get_chat_model(**kwargs) -> DoubaoClient:
    return get_llm(**kwargs)
