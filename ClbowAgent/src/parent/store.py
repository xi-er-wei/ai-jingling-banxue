# -*- coding: utf-8 -*-
"""家长端数据层（账号 / 家庭 / 孩子 / 设备绑定 / 令牌 / 音色设置）

目录约定（根目录 = ClbowAgent/data/parent/）：
  db.json   单文件存储，全部写操作走「临时文件 + os.replace」原子写

设计口径（与《灵动词宠家长端-功能与云端需求说明书》P0 对齐）：
  - 一个微信账号 = 一个家庭（一期）；家庭下可挂多个孩子
  - 孩子 child_id 同时是学习域（src.study.store）的 speaker，设备绑定后
    语音会话也用 child_id 落库，家长端与设备看到的是一份数据
  - 设备与孩子：设备绑家庭（一台设备可服务全家），学习数据默认记到家庭第一个孩子
  - 令牌为不透明随机串，落库校验，支持过期时间；不引入 JWT 依赖

注意：本模块只做存储，不做业务校验（跨家庭越权由 routes 层判）。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
from datetime import datetime, timedelta
from pathlib import Path

from src.core.config import BASE_DIR, get_settings
from src.study import store as study_store

PARENT_DIR = Path(BASE_DIR) / "data" / "parent"
DB_PATH = PARENT_DIR / "db.json"

_LOCK = threading.RLock()

_MAC_HEX_RE = re.compile(r"^[0-9A-Fa-f]{12}$")

# 各年级默认每日新词量（与学习方案定稿一致）
_GRADE_DAILY_WORDS = {1: 3, 2: 3, 3: 6, 4: 6, 5: 8, 6: 8, 7: 10, 8: 10, 9: 10}


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def default_daily_words(grade) -> int:
    try:
        g = int(grade)
    except (TypeError, ValueError):
        g = 3
    return _GRADE_DAILY_WORDS.get(g, 6)


def normalize_device_code(value: str) -> str:
    """把各种写法的机身码统一成 AA:BB:CC:DD:EE:FF；格式不合法返回空串。

    兼容小程序传「44b176ced2a0」「44-b1-76-ce-d2-a0」「44:B1:76:CE:D2:A0」。
    """
    raw = (value or "").strip()
    if not raw:
        return ""
    hex_only = re.sub(r"[:\-_.\s]", "", raw)
    if not _MAC_HEX_RE.match(hex_only):
        return ""
    hex_only = hex_only.upper()
    return ":".join(hex_only[i:i + 2] for i in range(0, 12, 2))


# --------------------------------------------------------------------------
# 底层读写
# --------------------------------------------------------------------------
def _empty_db() -> dict:
    return {
        "version": 1,
        "accounts": {},   # openid -> account
        "families": {},   # family_id -> family
        "children": {},   # child_id -> child
        "device_credentials": {},
        "pairing_codes": {},
        "devices": {},    # device_code -> binding
        "tokens": {},     # token -> {openid, kind, expires_at}
        "mastered": {},   # child_id -> [word_id]
        "voices": {},     # child_id -> {voice_id, speed, volume}
    }


def _load() -> dict:
    try:
        with open(DB_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return _empty_db()
    except Exception as e:
        raise RuntimeError("parent_database_unreadable") from e
    if not isinstance(data, dict):
        raise RuntimeError("parent_database_invalid")
    base = _empty_db()
    base.update({k: v for k, v in data.items() if k in base})
    return base


def _save(db: dict) -> None:
    PARENT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DB_PATH.with_name(DB_PATH.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DB_PATH)


def _new_id(prefix: str, hex_len: int = 8) -> str:
    return prefix + secrets.token_hex(hex_len // 2)


# --------------------------------------------------------------------------
# 账号 / 家庭 / 孩子
# --------------------------------------------------------------------------
def _new_child(family_id: str, nickname: str = "宝贝", grade: int = 3,
               textbook_id: str = "renjiao", term: str = "上") -> dict:
    child_id = _new_id("c_", 10)
    child = {
        "id": child_id,
        "family_id": family_id,
        "nickname": nickname or "宝贝",
        "avatar": "",
        "grade": int(grade),
        "textbook_id": textbook_id or "renjiao",
        "term": term or "上",
        "daily_words": default_daily_words(grade),
        "order": "sequence",
        "unit": None,
        "new_review_ratio": 0.3,
        "config_version": 1,
        "push": {
            "enabled": True,
            "remind_time": "19:00",
            "dnd_start": "21:30",
            "dnd_end": "07:00",
        },
        "created_at": _now_str(),
    }
    study_store.save_plan(child_id, {
        "textbook": child["textbook_id"],
        "grade": child["grade"],
        "daily_words": child["daily_words"],
        "order": child["order"],
        "unit": child["unit"],
        "cursor": 0,
    })
    return child


def get_or_create_account(openid: str, nickname: str = "", avatar: str = "") -> dict:
    """登录时调用：账号不存在则建家庭 + 默认孩子（保证小程序首屏有数据）。"""
    with _LOCK:
        db = _load()
        account = db["accounts"].get(openid)
        if account:
            if nickname:
                account["nickname"] = nickname
            if avatar:
                account["avatar"] = avatar
            db["accounts"][openid] = account
            _save(db)
            return account

        family_id = _new_id("f_", 8)
        db["families"][family_id] = {
            "id": family_id,
            "name": "我的家庭",
            "owner_openid": openid,
            "created_at": _now_str(),
        }
        child = _new_child(family_id)
        db["children"][child["id"]] = child
        account = {
            "account_id": _new_id("a_", 8),
            "openid": openid,
            "family_id": family_id,
            "nickname": nickname or "",
            "avatar": avatar or "",
            "created_at": _now_str(),
        }
        db["accounts"][openid] = account
        _save(db)
        return account


def get_family(family_id: str) -> dict | None:
    with _LOCK:
        return _load()["families"].get(family_id)


def get_child(child_id: str) -> dict | None:
    with _LOCK:
        return _load()["children"].get(child_id)


def children_of(family_id: str) -> list[dict]:
    with _LOCK:
        db = _load()
        out = [c for c in db["children"].values() if c.get("family_id") == family_id]
    return sorted(out, key=lambda c: c.get("created_at", ""))


def create_child(family_id: str, nickname: str = "宝贝", grade: int = 3,
                 textbook_id: str = "renjiao", term: str = "上") -> dict:
    with _LOCK:
        db = _load()
        child = _new_child(family_id, nickname, grade, textbook_id, term)
        db["children"][child["id"]] = child
        _save(db)
        return child


def update_child(child_id: str, patch: dict) -> dict:
    """按白名单更新孩子档案，并同步学习计划；每次变更 config_version + 1。"""
    plan_keys = {"textbook_id": "textbook", "grade": "grade", "daily_words": "daily_words",
                 "order": "order", "unit": "unit"}
    with _LOCK:
        db = _load()
        child = db["children"].get(child_id)
        if not child:
            return {}
        changed = False
        for key in ("nickname", "avatar", "grade", "textbook_id", "term", "daily_words",
                    "order", "unit", "new_review_ratio", "push"):
            if key in patch and patch[key] is not None:
                child[key] = patch[key]
                changed = True
        if changed:
            child["config_version"] = int(child.get("config_version") or 1) + 1
            db["children"][child_id] = child
            _save(db)

        plan = study_store.load_plan(child_id)
        for src, dst in plan_keys.items():
            if src in patch and patch[src] is not None:
                plan[dst] = child[src]
        study_store.save_plan(child_id, plan)
        return child


# --------------------------------------------------------------------------
# 设备绑定（设备绑家庭，不绑单个孩子）
# --------------------------------------------------------------------------
def default_child_of_family(family_id: str) -> str:
    """家庭默认孩子：按创建时间取第一个；声纹就绪前，设备学到的数据都记在这个孩子名下。"""
    with _LOCK:
        db = _load()
        kids = [c for c in db["children"].values() if c.get("family_id") == family_id]
    kids.sort(key=lambda c: c.get("created_at", ""))
    return kids[0]["id"] if kids else ""


def device_of_child(child_id: str) -> dict | None:
    """孩子所在的家庭绑了哪台设备（一台设备服务全家，任取一台返回给档案页展示）。"""
    with _LOCK:
        db = _load()
        child = db["children"].get(child_id)
        if not child:
            return None
        family_id = child.get("family_id")
        for code, bind in sorted(db["devices"].items(), key=lambda kv: kv[1].get("bound_at", "")):
            if bind.get("family_id") == family_id:
                out = dict(bind)
                out["device_code"] = code
                return out
    return None


def devices_of_family(family_id: str) -> list[dict]:
    """家庭名下全部设备，按绑定时间升序。"""
    with _LOCK:
        db = _load()
        out = []
        for code, bind in db["devices"].items():
            if bind.get("family_id") != family_id:
                continue
            item = dict(bind)
            item["device_code"] = code
            out.append(item)
    out.sort(key=lambda d: d.get("bound_at", ""))
    return out


def binding_of_device(device_code: str) -> dict | None:
    code = normalize_device_code(device_code)
    if not code:
        return None
    with _LOCK:
        bind = _load()["devices"].get(code)
        if not bind:
            return None
        out = dict(bind)
        out["device_code"] = code
        return out


def child_id_of_device(device_code: str) -> str:
    """设备当前该记到谁名下：家庭默认孩子。声纹接入后改为「识别结果优先，默认孩子兜底」。"""
    bind = binding_of_device(device_code)
    if not bind:
        return ""
    return default_child_of_family(bind.get("family_id", ""))


def bind_device(family_id: str, device_code: str) -> dict:
    """把设备绑定到家庭；同一家庭重复绑定幂等，跨家庭冲突抛 ValueError。"""
    code = normalize_device_code(device_code)
    if not code:
        raise ValueError("invalid_device_code")
    with _LOCK:
        db = _load()
        if family_id not in db["families"]:
            raise ValueError("family_not_found")

        exists = db["devices"].get(code)
        if exists:
            if exists.get("family_id") != family_id:
                raise ValueError("device_bound_other_family")
            out = dict(exists)
            out["device_code"] = code
            return out

        bind = {
            "device_id": code,
            "binding_id": secrets.token_hex(16),
            "family_id": family_id,
            "bound_at": _now_str(),
            "last_seen": "",
        }
        db["devices"][code] = bind
        _save(db)
        out = dict(bind)
        out["device_code"] = code
        return out


def unbind_device(family_id: str, device_code: str) -> dict:
    code = normalize_device_code(device_code)
    if not code:
        raise ValueError("invalid_device_code")
    with _LOCK:
        db = _load()
        bind = db["devices"].get(code)
        if not bind:
            raise ValueError("not_bound")
        if bind.get("family_id") != family_id:
            raise ValueError("device_bound_other_family")
        del db["devices"][code]
        _save(db)
        out = dict(bind)
        out["device_code"] = code
        return out


def touch_device(device_code: str) -> None:
    """设备每次 WS 连上来时刷新 last_seen（60 秒内不重复写盘，避免频繁 IO）。"""
    code = normalize_device_code(device_code)
    if not code:
        return
    now = _now_str()
    with _LOCK:
        db = _load()
        bind = db["devices"].get(code)
        if not bind:
            return
        last = bind.get("last_seen") or ""
        if last:
            try:
                if (datetime.strptime(now, "%Y-%m-%d %H:%M:%S")
                        - datetime.strptime(last, "%Y-%m-%d %H:%M:%S")).total_seconds() < 60:
                    return
            except ValueError:
                pass
        bind["last_seen"] = now
        db["devices"][code] = bind
        _save(db)


# --------------------------------------------------------------------------
# 令牌
# --------------------------------------------------------------------------
def issue_tokens(openid: str) -> dict:
    settings = get_settings()
    now = datetime.now()
    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(32)
    with _LOCK:
        db = _load()
        # 顺手清理过期令牌，避免 db.json 无限膨胀
        expired = [t for t, v in db["tokens"].items()
                   if (v.get("expires_at") or "") <= now.strftime("%Y-%m-%d %H:%M:%S")]
        for t in expired:
            del db["tokens"][t]
        db["tokens"][access] = {
            "openid": openid,
            "kind": "access",
            "expires_at": (now + timedelta(seconds=settings.parent_token_ttl_sec)).strftime("%Y-%m-%d %H:%M:%S"),
        }
        db["tokens"][refresh] = {
            "openid": openid,
            "kind": "refresh",
            "expires_at": (now + timedelta(seconds=settings.parent_refresh_ttl_sec)).strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save(db)
    return {
        "token": access,
        "refresh_token": refresh,
        "expires_in": settings.parent_token_ttl_sec,
    }


def account_by_token(token: str, kind: str = "access") -> dict | None:
    token = (token or "").strip()
    if not token:
        return None
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK:
        db = _load()
        meta = db["tokens"].get(token)
        if not meta or meta.get("kind") != kind:
            return None
        if (meta.get("expires_at") or "") <= now:
            del db["tokens"][token]
            _save(db)
            return None
        return db["accounts"].get(meta.get("openid"))


def revoke_token(token: str) -> None:
    with _LOCK:
        db = _load()
        if db["tokens"].pop((token or "").strip(), None) is not None:
            _save(db)


# --------------------------------------------------------------------------
# 错词本 / 音色设置
# --------------------------------------------------------------------------
def mastered_words(child_id: str) -> list[str]:
    with _LOCK:
        return list(_load()["mastered"].get(child_id) or [])


def mark_mastered(child_id: str, word_id: str) -> None:
    with _LOCK:
        db = _load()
        items = db["mastered"].setdefault(child_id, [])
        if word_id and word_id not in items:
            items.append(word_id)
            _save(db)


def voice_settings(child_id: str) -> dict:
    with _LOCK:
        saved = dict(_load()["voices"].get(child_id) or {})
    saved.setdefault("voice_id", get_settings().doubao_tts_voice)
    saved.setdefault("speed", 1.0)
    saved.setdefault("volume", 70)
    return saved


def set_voice_settings(child_id: str, voice_id: str, speed: float, volume: int) -> dict:
    with _LOCK:
        db = _load()
        db["voices"][child_id] = {
            "voice_id": voice_id,
            "speed": speed,
            "volume": int(volume),
            "updated_at": _now_str(),
        }
        _save(db)
    return voice_settings(child_id)
