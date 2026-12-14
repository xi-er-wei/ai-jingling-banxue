"""在线会话与 alarm revision 的云承载（T3）

设计要点：
- 受 STORAGE_BACKEND 控制：json=纯内存（完全不连 Redis）；mysql=尝试连接华为云 DCS Redis，
  连接失败自动降级为纯内存，绝不影响 WebSocket 握手与演示。
- 会话里只有「可序列化元数据」进 Redis：device_id / connection_id / speaker /
  device_authenticated / connected_at；连接对象本身仍留在 AudioServer.sessions 进程内，
  靠 device_id 关联。
- key 设计：会话 sess:{device_id}（TTL = 3 × 心跳）；闹钟版本号 alarm_rev:{family_id}（无 TTL，重启不丢）。
- 代码中暂无设备心跳与 alarm 业务，心跳周期先按 30s 约定（TTL=90s）；alarm_rev 读写接口已就绪，
  业务侧接入后即可用，无需再改本模块。
"""
import json
import threading
import time

from src.core.config import get_settings

# 设备心跳周期（秒）：当前协议无显式心跳，按 30s 约定；会话 TTL 取 3 倍
SESSION_HEARTBEAT_SEC = 30
SESSION_TTL_SEC = SESSION_HEARTBEAT_SEC * 3

_redis_lock = threading.Lock()
_redis_client = None
_redis_failed = False


def _redis_enabled():
    """仅当 STORAGE_BACKEND=mysql 时启用 Redis；json 模式保持纯内存。"""
    try:
        return (get_settings().storage_backend or "json").strip().lower() == "mysql"
    except Exception:
        return False


def get_redis():
    """返回可用的 redis 客户端；未启用/连不上返回 None（调用方降级纯内存）。"""
    global _redis_client, _redis_failed
    if not _redis_enabled():
        return None
    if _redis_client is not None:
        return _redis_client
    with _redis_lock:
        if _redis_client is not None:
            return _redis_client
        if _redis_failed:
            return None
        try:
            import redis

            s = get_settings()
            client = redis.Redis(
                host=s.redis_host,
                port=int(s.redis_port),
                password=s.redis_password or None,
                db=int(s.redis_db),
                socket_connect_timeout=2,
                socket_timeout=2,
                decode_responses=True,
            )
            client.ping()
            _redis_client = client
            return client
        except Exception as e:
            _redis_failed = True
            print(f"[会话][redis] 不可用，降级纯内存: {e}")
            return None


def mirror_session(session):
    """把会话的可序列化元数据写入 Redis（sess:{device_id}，TTL=3×心跳）。失败静默降级。"""
    client = get_redis()
    if client is None:
        return
    try:
        device_id = getattr(session, "device_id", "") or ""
        if not device_id:
            return
        meta = {
            "device_id": device_id,
            "connection_id": getattr(session, "connection_id", ""),
            "speaker": getattr(session, "speaker", ""),
            "device_authenticated": bool(getattr(session, "device_authenticated", False)),
            "connected_at": time.time(),
        }
        client.set(f"sess:{device_id}", json.dumps(meta, ensure_ascii=False), ex=SESSION_TTL_SEC)
    except Exception as e:
        print(f"[会话][redis] mirror_session 失败，降级纯内存: {e}")


def drop_session(device_id):
    """设备断开时删除会话元数据（不影响进程内连接对象）。"""
    client = get_redis()
    if client is None or not device_id:
        return
    try:
        client.delete(f"sess:{device_id}")
    except Exception as e:
        print(f"[会话][redis] drop_session 失败: {e}")


def get_session_meta(device_id):
    """跨进程读取某设备的会话元数据；不存在/未启用返回 None。"""
    client = get_redis()
    if client is None or not device_id:
        return None
    try:
        raw = client.get(f"sess:{device_id}")
        return json.loads(raw) if raw else None
    except Exception as e:
        print(f"[会话][redis] get_session_meta 失败: {e}")
        return None


def get_alarm_rev(family_id):
    """读某家庭的闹钟版本号；未启用/不存在返回 0。"""
    client = get_redis()
    if client is None or not family_id:
        return 0
    try:
        raw = client.get(f"alarm_rev:{family_id}")
        return int(raw) if raw is not None else 0
    except Exception as e:
        print(f"[会话][redis] get_alarm_rev 失败: {e}")
        return 0


def bump_alarm_rev(family_id):
    """把某家庭闹钟版本号 +1 持久化（无 TTL，进程重启不丢），返回新版本号。"""
    client = get_redis()
    if client is None or not family_id:
        return 0
    try:
        return int(client.incr(f"alarm_rev:{family_id}"))
    except Exception as e:
        print(f"[会话][redis] bump_alarm_rev 失败: {e}")
        return 0