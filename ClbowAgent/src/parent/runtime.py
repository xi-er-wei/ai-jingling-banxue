# -*- coding: utf-8 -*-
"""语音运行时桥接：让 HTTP 接口层能查设备在线状态、下发音量。

audio_server 与本模块不互相 import（避免循环依赖）：
  audio_server.main() 启动时调用 bind(server, loop)
  HTTP 路由通过 find_session() 查会话、send_volume() 下发 MCP 指令
"""
from __future__ import annotations

import asyncio
import json

from src.parent.store import normalize_device_code

_server = None
_loop = None


def bind(server, loop) -> None:
    global _server, _loop
    _server = server
    _loop = loop


def get_server():
    return _server


def find_session(device_code: str):
    """按机身码找当前在线的设备会话；不在线返回 None。"""
    code = normalize_device_code(device_code)
    if not code or _server is None:
        return None
    session = getattr(_server, "sessions", {}).get(code)
    if (session is not None and getattr(session, "connected", False)
            and getattr(session, "device_authenticated", False)):
        return session
    return None


def is_online(device_code: str) -> bool:
    return find_session(device_code) is not None


def scene_of(device_code: str) -> str:
    session = find_session(device_code)
    return getattr(session, "ui_scene", "") if session else ""


def send_volume(device_code: str, volume: int) -> bool:
    """通过 MCP 调设备现成工具 self.audio_speaker.set_volume；离线返回 False。"""
    session = find_session(device_code)
    if session is None or _loop is None:
        return False

    session.device_volume = int(volume)
    payload = json.dumps(
        {
            "type": "mcp",
            "payload": {
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {
                    "name": "self.audio_speaker.set_volume",
                    "arguments": {"volume": int(volume)},
                },
                "id": 1,
            },
        },
        separators=(",", ":"),
    )

    return _schedule_send(session, payload, f"音量 {volume}")


def send_json(device_code: str, message: dict) -> bool:
    """给在线设备下发一条 JSON（供后续场景切换/提醒复用）。"""
    session = find_session(device_code)
    if session is None or _loop is None:
        return False
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    return _schedule_send(session, payload, "消息")


def _schedule_send(session, payload: str, label: str) -> bool:
    """把发送调度进语音主循环（HTTP 同步接口跑在线程池，不能直接 await）。"""
    if _loop is None:
        return False

    async def _send():
        try:
            if (not session.connected or not session.device_authenticated
                    or find_session(session.device_id) is not session):
                return
            await session.websocket.send(payload)
        except Exception as e:
            print(f"[家长端] {label}下发失败: {e}")

    try:
        _loop.call_soon_threadsafe(lambda: asyncio.create_task(_send()))
        return True
    except Exception as e:
        print(f"[家长端] {label}调度失败: {e}")
        return False


def disconnect(device_code: str) -> bool:
    session = find_session(device_code)
    if session is None or _loop is None:
        return False
    session.device_authenticated = False
    _loop.call_soon_threadsafe(lambda: asyncio.create_task(session.websocket.close(1000, "binding changed")))
    return True
