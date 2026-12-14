# -*- coding: utf-8 -*-
"""家长端接口审计日志：一行一条 JSON，写满 5 MB 后滚动为 audit.log.1。

只记录「谁在什么时候访问了哪个接口」，不记录请求体与令牌，避免密钥/隐私落盘。
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime

from src.parent import store

MAX_BYTES = 5 * 1024 * 1024

_LOCK = threading.Lock()


def _audit_path():
    # 每次取 store.PARENT_DIR，便于测试与部署时改数据目录
    return store.PARENT_DIR / "audit.log"


def record(ip: str, account_id: str, method: str, path: str, status: int, cost_ms: float) -> None:
    line = json.dumps(
        {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "ip": ip,
            "account_id": account_id,
            "method": method,
            "path": path,
            "status": status,
            "cost_ms": round(cost_ms, 1),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    try:
        with _LOCK:
            target = _audit_path()
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and target.stat().st_size >= MAX_BYTES:
                target.replace(target.with_name("audit.log.1"))
            with open(target, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception as e:
        print(f"[家长端][audit] 写入失败: {e}")


def now_ms() -> float:
    return time.perf_counter() * 1000
