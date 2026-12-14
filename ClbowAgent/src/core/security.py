# -*- coding: utf-8 -*-
"""安全防护模块: MAC 校验 / IP 限流 / 认证失败自动封禁

用于 audio_server (WebSocket) 与 ota_config_server (HTTP) 两个入口,
抵御公网扫描器与未授权设备盗取接口:
- is_valid_mac:   设备 ID 必须为合法 MAC 格式
- IpRateLimiter:  单 IP 固定窗口限流
- AuthFailBanList: 单 IP 连续认证失败 N 次后自动封禁一段时间
"""
import hmac
import re
import threading
import time

_MAC_RE = re.compile(r"^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")


def is_valid_mac(value: str) -> bool:
    """校验 MAC 地址格式 (aa:bb:cc:dd:ee:ff, 大小写均可)"""
    if not value:
        return False
    return bool(_MAC_RE.match(value.strip()))


def token_equals(provided: str, expected: str) -> bool:
    """恒定时间比较 token, 防时序侧信道"""
    if not expected:
        return True
    return hmac.compare_digest(provided.encode(), expected.encode())


class IpRateLimiter:
    """单 IP 固定窗口限流器 (线程安全)"""

    def __init__(self, max_per_window: int, window_seconds: float = 60.0):
        self.max_per_window = max_per_window
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits = {}
        self._ops = 0

    def allow(self, ip: str) -> bool:
        now = time.time()
        with self._lock:
            self._ops += 1
            if self._ops >= 256:
                self._ops = 0
                expired = [k for k, (start, _) in self._hits.items()
                           if now - start >= self.window_seconds]
                for k in expired:
                    del self._hits[k]

            start, count = self._hits.get(ip, (now, 0))
            if now - start >= self.window_seconds:
                self._hits[ip] = (now, 1)
                return True
            if count >= self.max_per_window:
                return False
            self._hits[ip] = (start, count + 1)
            return True


class AuthFailBanList:
    """认证失败自动封禁: 失败 max_fails 次后封禁 ban_seconds (线程安全)"""

    def __init__(self, max_fails: int = 5, ban_seconds: float = 1800.0):
        self.max_fails = max_fails
        self.ban_seconds = ban_seconds
        self._lock = threading.Lock()
        self._fails = {}
        self._banned = {}

    def is_banned(self, ip: str) -> bool:
        with self._lock:
            until = self._banned.get(ip)
            if until is None:
                return False
            if time.time() >= until:
                del self._banned[ip]
                self._fails.pop(ip, None)
                return False
            return True

    def record_fail(self, ip: str) -> bool:
        """记录一次认证失败; 返回本次是否触发了封禁"""
        with self._lock:
            count = self._fails.get(ip, 0) + 1
            self._fails[ip] = count
            if count >= self.max_fails:
                self._banned[ip] = time.time() + self.ban_seconds
                self._fails[ip] = 0
                return True
            return False

    def record_success(self, ip: str) -> None:
        """认证成功后清零失败计数"""
        with self._lock:
            self._fails.pop(ip, None)