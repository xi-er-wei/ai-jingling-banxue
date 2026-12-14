"""设备-账号绑定与账号记忆持久化 (MySQL)

多设备接入支持：
- devices 表: device_id (PK) -> phone (一台设备只能绑定一个账号, 换绑覆盖)
- account_sessions 表: phone (PK) -> 对话记忆 JSON (一个账号可绑定多台设备, 记忆按账号隔离)

使用 PyMySQL 驱动 (纯 Python 实现, 无 C 依赖); 单连接 + 线程锁保护并发,
读写前自动 ping 重连, 保证服务长时间运行后 MySQL 连接闪断可自愈。
"""
import json
import re
import threading
from datetime import datetime
from typing import List, Optional

import pymysql
from pymysql.cursors import DictCursor

from src.core.config import get_settings

PHONE_RE = re.compile(r"^1[3-9]\d{9}$")


def is_valid_phone(phone: str) -> bool:
    return bool(phone) and bool(PHONE_RE.match(phone))


def mask_phone(phone: str) -> str:
    if phone and len(phone) >= 7:
        return phone[:3] + "****" + phone[-4:]
    return phone or ""


_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS devices (
        device_id      VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL,
        phone          VARCHAR(20)  CHARACTER SET utf8mb4 NOT NULL,
        nickname       VARCHAR(64)  CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
        student_stage  VARCHAR(32)  CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
        created_at     DATETIME NOT NULL,
        updated_at     DATETIME NOT NULL,
        last_active_at DATETIME NOT NULL,
        PRIMARY KEY (device_id),
        KEY idx_devices_phone (phone)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS account_sessions (
        phone         VARCHAR(20) CHARACTER SET utf8mb4 NOT NULL,
        messages_json MEDIUMTEXT CHARACTER SET utf8mb4 NOT NULL,
        updated_at    DATETIME NOT NULL,
        PRIMARY KEY (phone)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
)

_TIME_FIELDS = ("created_at", "updated_at", "last_active_at")


def _row_to_dict(row) -> dict:
    d = dict(row)
    for k in _TIME_FIELDS:
        if isinstance(d.get(k), datetime):
            d[k] = d[k].strftime("%Y-%m-%d %H:%M:%S")
    return d


class DeviceAccountStore:
    """设备-账号绑定与账号记忆存储 (MySQL, 线程安全)"""

    def __init__(self, db_config: Optional[dict] = None):
        """初始化存储

        Args:
            db_config: 可选的连接配置覆盖 {host, port, user, password, database};
                       缺省从全局配置 (.env 的 DEVICE_DB_*) 读取
        """
        settings = get_settings()
        cfg = db_config or {
            "host": settings.device_db_host,
            "port": settings.device_db_port,
            "user": settings.device_db_user,
            "password": settings.device_db_password,
            "database": settings.device_db_name,
        }
        self.db_config = {
            "host": cfg["host"],
            "port": int(cfg["port"]),
            "user": cfg["user"],
            "password": cfg["password"],
            "database": cfg["database"],
            "charset": "utf8mb4",
            "cursorclass": DictCursor,
            "autocommit": True,
            "connect_timeout": 10,
        }
        self.db_path = f"mysql://{cfg['host']}:{cfg['port']}/{cfg['database']}"
        self._lock = threading.Lock()
        self._conn = self._connect()
        with self._lock:
            with self._conn.cursor() as cur:
                for stmt in _SCHEMA_STATEMENTS:
                    cur.execute(stmt)

    def _connect(self) -> pymysql.connections.Connection:
        try:
            return pymysql.connect(**self.db_config)
        except pymysql.err.OperationalError as e:
            # 1049 = 库不存在: 自动建库 (utf8mb4) 后重试, 免去部署时手工建库步骤
            if e.args and e.args[0] == 1049:
                dbname = self.db_config["database"]
                if all(c.isalnum() or c == "_" for c in dbname):
                    cfg = dict(self.db_config)
                    cfg.pop("database")
                    try:
                        conn = pymysql.connect(**cfg)
                        with conn.cursor() as cur:
                            cur.execute(
                                f"CREATE DATABASE IF NOT EXISTS `{dbname}` "
                                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
                        conn.close()
                        return pymysql.connect(**self.db_config)
                    except Exception:
                        pass
            raise RuntimeError(
                f"MySQL 连接失败 ({self.db_config['host']}:{self.db_config['port']}"
                f"/{self.db_config['database']}): {e}"
            ) from e

    def _ensure_conn(self):
        """确保连接可用: MySQL 服务端会超时断开空闲连接, 读写前 ping 自愈"""
        try:
            self._conn.ping(reconnect=True)
        except Exception:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = self._connect()

    @staticmethod
    def _now() -> datetime:
        return datetime.now().replace(microsecond=0)

    # ---------- 设备绑定 ----------

    def bind_device(self, device_id: str, phone: str, nickname: str = "",
                    student_stage: str = "") -> dict:
        """绑定设备到账号 (一台设备只能绑定一个账号, 重复绑定覆盖旧的)"""
        if not device_id or device_id == "unknown":
            return {"ok": False, "message": "设备 ID 无效"}
        if not is_valid_phone(phone):
            return {"ok": False, "message": "手机号格式无效 (需 11 位大陆手机号)"}

        now = self._now()
        with self._lock:
            self._ensure_conn()
            with self._conn.cursor() as cur:
                cur.execute("SELECT phone FROM devices WHERE device_id=%s", (device_id,))
                old = cur.fetchone()
                cur.execute(
                    """INSERT INTO devices (device_id, phone, nickname, student_stage,
                                            created_at, updated_at, last_active_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)
                       ON DUPLICATE KEY UPDATE
                            phone=VALUES(phone),
                            nickname=IF(VALUES(nickname)!='', VALUES(nickname), devices.nickname),
                            student_stage=IF(VALUES(student_stage)!='', VALUES(student_stage), devices.student_stage),
                            updated_at=VALUES(updated_at),
                            last_active_at=VALUES(last_active_at)""",
                    (device_id, phone, nickname, student_stage, now, now, now))
        prev = old["phone"] if old else ""
        msg = f"绑定成功: {mask_phone(phone)}"
        if prev and prev != phone:
            msg += f" (原绑定 {mask_phone(prev)} 已解绑)"
        return {"ok": True, "message": msg, "previous_phone": prev, "phone": phone}

    def unbind_device(self, device_id: str) -> dict:
        with self._lock:
            self._ensure_conn()
            with self._conn.cursor() as cur:
                cur.execute("SELECT phone FROM devices WHERE device_id=%s", (device_id,))
                row = cur.fetchone()
                if not row:
                    return {"ok": False, "message": "该设备未绑定账号"}
                cur.execute("DELETE FROM devices WHERE device_id=%s", (device_id,))
        return {"ok": True, "message": f"已解绑 {mask_phone(row['phone'])}", "phone": row["phone"]}

    def get_device(self, device_id: str) -> Optional[dict]:
        with self._lock:
            self._ensure_conn()
            with self._conn.cursor() as cur:
                cur.execute(
                    """SELECT device_id, phone, nickname, student_stage,
                              created_at, updated_at, last_active_at
                       FROM devices WHERE device_id=%s""", (device_id,))
                row = cur.fetchone()
        return _row_to_dict(row) if row else None

    def get_bound_phone(self, device_id: str) -> Optional[str]:
        d = self.get_device(device_id)
        return d["phone"] if d else None

    def list_devices(self) -> List[dict]:
        with self._lock:
            self._ensure_conn()
            with self._conn.cursor() as cur:
                cur.execute(
                    """SELECT device_id, phone, nickname, student_stage,
                              created_at, updated_at, last_active_at
                       FROM devices ORDER BY updated_at DESC""")
                rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]

    def get_account_devices(self, phone: str) -> List[dict]:
        with self._lock:
            self._ensure_conn()
            with self._conn.cursor() as cur:
                cur.execute(
                    """SELECT device_id, phone, nickname, student_stage,
                              created_at, updated_at, last_active_at
                       FROM devices WHERE phone=%s ORDER BY updated_at DESC""",
                    (phone,))
                rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]

    def touch_device(self, device_id: str):
        """更新设备最后活跃时间 (尽力而为, 不抛异常)"""
        try:
            with self._lock:
                self._ensure_conn()
                with self._conn.cursor() as cur:
                    cur.execute(
                        "UPDATE devices SET last_active_at=%s WHERE device_id=%s",
                        (self._now(), device_id))
        except Exception:
            pass

    # ---------- 账号对话记忆 ----------

    def save_account_history(self, phone: str, history: list):
        """保存账号对话记忆 (不含 system 提示词; 同账号多设备并发时后写覆盖)

        空历史不落盘: 避免"绑定后未对话就断开"的空会话清掉账号原有记忆。
        """
        if not phone or not isinstance(history, list) or not history:
            return
        try:
            payload = json.dumps(history, ensure_ascii=False)
            with self._lock:
                self._ensure_conn()
                with self._conn.cursor() as cur:
                    cur.execute(
                        """INSERT INTO account_sessions (phone, messages_json, updated_at)
                           VALUES (%s,%s,%s)
                           ON DUPLICATE KEY UPDATE
                                messages_json=VALUES(messages_json),
                                updated_at=VALUES(updated_at)""",
                        (phone, payload, self._now()))
        except Exception:
            pass

    def load_account_history(self, phone: str) -> list:
        """载入账号对话记忆, 无记录返回空列表"""
        if not phone:
            return []
        try:
            with self._lock:
                self._ensure_conn()
                with self._conn.cursor() as cur:
                    cur.execute(
                        "SELECT messages_json FROM account_sessions WHERE phone=%s",
                        (phone,))
                    row = cur.fetchone()
        except Exception:
            return []
        if not row:
            return []
        try:
            data = json.loads(row["messages_json"])
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def clear_account_history(self, phone: str) -> dict:
        with self._lock:
            self._ensure_conn()
            with self._conn.cursor() as cur:
                cur.execute("DELETE FROM account_sessions WHERE phone=%s", (phone,))
                deleted = cur.rowcount
        return {"ok": True, "message": f"已清空 {mask_phone(phone)} 的对话记忆 (删除 {deleted} 条记录)"}

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass