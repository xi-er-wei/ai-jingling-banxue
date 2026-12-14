# -*- coding: utf-8 -*-
"""家长端小程序接口（12 条 P0 契约 + 4 条补充：刷新令牌 / 设备列表 / 音色列表 / 建孩子）

统一响应包络：{"code": 0, "msg": "ok", "data": {...}}
- 业务错误同样返回 HTTP 200，用 code 区分（小程序按 code 分支即可）
- 鉴权：Authorization: Bearer <token>，token 由 /auth/wechat/login 下发

路由归属：本文件只服务家长端；设备链路仍是 /api/*（src/api/app.py）与 WS，
两边的数据通过 child_id（= 学习域 speaker）打通，互不直接调用。
"""
from __future__ import annotations

import hashlib

import httpx
from fastapi import APIRouter, Depends, Header, Query, Request

from src.core.config import get_settings
from src.core.security import IpRateLimiter
from src.parent import runtime, service, store, device_identity

router = APIRouter(prefix="", tags=["parent"])

_login_limiter = IpRateLimiter(20)
_pairing_limiter = IpRateLimiter(5)


class BizError(Exception):
    """业务异常：由 app 层统一转成 {code,msg,data} 包络。"""

    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code
        self.msg = msg


def ok(data=None, msg: str = "ok") -> dict:
    return {"code": 0, "msg": msg, "data": data if data is not None else {}}


def _fail(code: int, msg: str, data=None) -> dict:
    return {"code": code, "msg": msg, "data": data if data is not None else {}}


# --------------------------------------------------------------------------
# 鉴权
# --------------------------------------------------------------------------
def current_account(request: Request, authorization: str | None = Header(default=None)) -> dict:
    token = (authorization or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    account = store.account_by_token(token)
    if not account:
        raise BizError(40101, "登录状态失效，请重新登录")
    # 供审计中间件记录「谁访问了哪个接口」
    request.state.account_id = account.get("account_id", "")
    return account


def _wx_openid(code: str, dev_openid: str = "") -> str:
    """有 AppID/Secret 走微信 code2session；没配则走开发登录（便于小程序组联调）。"""
    s = get_settings()
    if s.wx_appid and s.wx_appsecret:
        try:
            resp = httpx.get(
                f"{s.wx_api_base}/sns/jscode2session",
                params={
                    "appid": s.wx_appid,
                    "secret": s.wx_appsecret,
                    "js_code": code,
                    "grant_type": "authorization_code",
                },
                timeout=6.0,
            )
            payload = resp.json()
        except Exception as e:
            print(f"[家长端] 微信登录请求失败: {e}")
            raise BizError(50301, "微信登录服务暂不可用，请稍后重试")
        openid = payload.get("openid")
        if not openid:
            raise BizError(40101, f"微信登录失败: {payload.get('errmsg') or 'code 无效'}")
        return openid

    # 开发模式：允许小程序用 dev:xxx 拿到稳定 openid，避免每次登录都建新家庭
    if not s.allow_dev_login:
        raise BizError(50301, "微信登录尚未配置")
    key = dev_openid or (code[4:] if code.startswith("dev:") else code)
    return "dev_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def _login_payload(account: dict) -> dict:
    tokens = store.issue_tokens(account["openid"])
    data = {
        **tokens,
        "account": {
            "account_id": account["account_id"],
            "openid": account["openid"],
            "nickname": account.get("nickname", ""),
            "avatar": account.get("avatar", ""),
        },
    }
    data.update(service.family_view(account))
    return data


@router.post("/auth/wechat/login")
def wechat_login(body: dict, request: Request):
    ip = request.client.host if request.client else "unknown"
    if not _login_limiter.allow(ip):
        raise BizError(42901, "登录请求过于频繁，请稍后再试")

    code = str((body or {}).get("code") or "").strip()
    dev_openid = str((body or {}).get("openid") or "").strip()
    if not code and not dev_openid:
        raise BizError(40001, "缺少 code")

    s = get_settings()
    if not (s.wx_appid and s.wx_appsecret) and not code and dev_openid:
        code = f"dev:{dev_openid}"

    openid = _wx_openid(code, dev_openid if not (s.wx_appid and s.wx_appsecret) else "")
    account = store.get_or_create_account(
        openid,
        nickname=str((body or {}).get("nickname") or ""),
        avatar=str((body or {}).get("avatar") or ""),
    )
    return ok(_login_payload(account))


@router.post("/auth/refresh")
def refresh_token(body: dict):
    token = str((body or {}).get("refresh_token") or "").strip()
    account = store.account_by_token(token, kind="refresh")
    if not account:
        raise BizError(40101, "刷新令牌已失效，请重新登录")
    store.revoke_token(token)
    return ok(_login_payload(account))


# --------------------------------------------------------------------------
# 家庭 / 孩子
# --------------------------------------------------------------------------
def _child_or_403(account: dict, child_id: str) -> dict:
    child = store.get_child(child_id or "")
    if not child or child.get("family_id") != account.get("family_id"):
        raise BizError(40301, "无权访问该孩子")
    return child


@router.get("/family")
def get_family(account: dict = Depends(current_account)):
    return ok(service.family_view(account))


@router.post("/children")
def create_child(body: dict, account: dict = Depends(current_account)):
    siblings = store.children_of(account["family_id"])
    if len(siblings) >= 5:
        raise BizError(40901, "一个家庭最多添加 5 个孩子")

    grade = _int(body.get("grade"), 3, 1, 9, "grade")
    nickname = str(body.get("nickname") or "宝贝").strip()[:20] or "宝贝"
    textbook_id = str(body.get("textbook_id") or "renjiao").strip()
    term = str(body.get("term") or "上").strip()
    if term not in ("上", "下"):
        raise BizError(40001, "term 只能是「上」或「下」")

    child = store.create_child(account["family_id"], nickname, grade, textbook_id, term)
    return ok(service.child_profile(child), msg="created")


@router.get("/children/{child_id}/profile")
def get_profile(child_id: str, account: dict = Depends(current_account)):
    child = _child_or_403(account, child_id)
    return ok(service.child_profile(child))


@router.put("/children/{child_id}/profile")
def put_profile(child_id: str, body: dict, account: dict = Depends(current_account)):
    child = _child_or_403(account, child_id)
    body = body or {}
    patch = {}

    if "nickname" in body:
        nickname = str(body.get("nickname") or "").strip()[:20]
        if not nickname:
            raise BizError(40001, "昵称不能为空")
        patch["nickname"] = nickname
    if "avatar" in body:
        patch["avatar"] = str(body.get("avatar") or "")[:512]
    if "grade" in body:
        patch["grade"] = _int(body.get("grade"), 3, 1, 9, "grade")
    if "textbook_id" in body:
        textbook_id = str(body.get("textbook_id") or "").strip()
        valid = {t["textbook_id"] for t in service.textbooks()}
        if valid and textbook_id not in valid:
            raise BizError(40001, "教材版本不存在")
        patch["textbook_id"] = textbook_id or "renjiao"
    if "term" in body:
        term = str(body.get("term") or "").strip()
        if term not in ("上", "下"):
            raise BizError(40001, "term 只能是「上」或「下」")
        patch["term"] = term
    if "daily_words" in body:
        patch["daily_words"] = _int(body.get("daily_words"), 6, 1, 999, "daily_words")
    if "order" in body:
        order = str(body.get("order") or "").strip()
        if order not in ("sequence", "random"):
            raise BizError(40001, "order 只能是 sequence 或 random")
        patch["order"] = order
    if "unit" in body:
        unit = body.get("unit")
        if unit in (None, "", 0):
            patch["unit"] = None
        else:
            patch["unit"] = _int(unit, 1, 1, 99, "unit")
    if "new_review_ratio" in body:
        try:
            ratio = float(body.get("new_review_ratio"))
        except (TypeError, ValueError):
            raise BizError(40001, "new_review_ratio 必须为 0~1 的数字")
        if not 0 <= ratio <= 1:
            raise BizError(40001, "new_review_ratio 必须为 0~1 的数字")
        patch["new_review_ratio"] = ratio
    if "push" in body and isinstance(body.get("push"), dict):
        patch["push"] = body["push"]

    if not patch:
        raise BizError(40001, "没有可更新的字段")

    updated = store.update_child(child_id, patch)
    if not updated:
        raise BizError(40401, "孩子不存在")
    return ok(service.child_profile(updated), msg="updated")


# --------------------------------------------------------------------------
# 学习数据
# --------------------------------------------------------------------------
@router.get("/study/plan/today")
def study_today(child_id: str = Query(...), account: dict = Depends(current_account)):
    _child_or_403(account, child_id)
    return ok(service.today_plan(child_id))


@router.get("/study/report/daily")
def study_daily(
    child_id: str = Query(...),
    date: str | None = Query(default=None, description="YYYY-MM-DD，默认今天"),
    account: dict = Depends(current_account),
):
    _child_or_403(account, child_id)
    try:
        return ok(service.daily_report(child_id, date))
    except ValueError:
        raise BizError(40001, "date 格式应为 YYYY-MM-DD")


@router.get("/study/report/weekly")
def study_weekly(
    child_id: str = Query(...),
    end_date: str | None = Query(default=None, description="YYYY-MM-DD，默认今天"),
    account: dict = Depends(current_account),
):
    _child_or_403(account, child_id)
    try:
        return ok(service.weekly_report(child_id, end_date))
    except ValueError:
        raise BizError(40001, "end_date 格式应为 YYYY-MM-DD")


@router.get("/study/mistakes")
def study_mistakes(
    child_id: str = Query(...),
    days: int = Query(default=30, ge=1, le=90),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
    include_mastered: bool = Query(default=False),
    account: dict = Depends(current_account),
):
    _child_or_403(account, child_id)
    items = service.mistakes(child_id, days, include_mastered)
    start = (page - 1) * page_size
    return ok({
        "total": len(items),
        "page": page,
        "page_size": page_size,
        "items": items[start:start + page_size],
    })


@router.delete("/study/mistakes/{word_id}")
def remove_mistake(word_id: str, child_id: str = Query(...), account: dict = Depends(current_account)):
    _child_or_403(account, child_id)
    store.mark_mastered(child_id, word_id)
    return ok({"child_id": child_id, "word_id": word_id, "mastered": True}, msg="removed")


@router.get("/study/wordbook")
def study_wordbook(
    child_id: str = Query(...),
    status: str = Query(default="all"),
    keyword: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
    account: dict = Depends(current_account),
):
    """单词本：按遗忘曲线查看已掌握 / 学习中 / 待复习，支持关键词与分页。"""
    _child_or_403(account, child_id)
    try:
        book = service.wordbook(child_id, status, keyword)
    except ValueError:
        raise BizError(40001, "status 只能是 all / mastered / learning / due")
    start = (page - 1) * page_size
    return ok({
        "child_id": child_id,
        "status": status,
        "counts": book["counts"],
        "total": len(book["items"]),
        "page": page,
        "page_size": page_size,
        "items": book["items"][start:start + page_size],
    })


# --------------------------------------------------------------------------
# 设备绑定
# --------------------------------------------------------------------------
_BIND_ERRORS = {
    "invalid_device_code": (40001, "机身码格式不正确，应为 12 位 MAC"),
    "family_not_found": (40101, "登录状态失效，请重新登录"),
    "device_bound_other_family": (40301, "该设备已被其他家庭绑定"),
    "not_bound": (40401, "设备未绑定"),
}


def _raise_bind_error(exc: ValueError):
    code, msg = _BIND_ERRORS.get(str(exc), (40901, "设备绑定失败"))
    raise BizError(code, msg)


@router.post("/family/bind-device")
def bind_device(body: dict, account: dict = Depends(current_account)):
    """设备绑家庭，不绑单个孩子；声纹就绪前学习数据记在家庭默认孩子名下。"""
    body = body or {}
    device_code = str(body.get("device_code") or body.get("device_id") or "").strip()
    # 兼容旧调用：传了 child_id 就校验归属，但不再作为绑定对象
    child_id = str(body.get("child_id") or "").strip()
    if child_id:
        _child_or_403(account, child_id)
    if not _pairing_limiter.allow(account["family_id"]):
        raise BizError(42901, "配对尝试过于频繁，请稍后再试")
    pin = body.get("pairing_code", "")
    if not isinstance(pin, str):
        raise BizError(40001, "请输入屏幕上的 8 位临时配对码")
    target = device_identity.pairing_target(pin)
    if target is None:
        raise BizError(40001, "配对码已失效，请在设备上重新开启配对")
    session = runtime.find_session(target["device_code"])
    if (session is None or not session.connected
            or session.connection_id != target["connection_id"]):
        raise BizError(50301, "配对设备已离线，请重新开启配对")
    try:
        bind = device_identity.claim(account["family_id"], pin, session.connection_id, device_code)
    except ValueError as e:
        if str(e) in {"invalid_pairing_code", "device_code_mismatch"}:
            raise BizError(40001, "配对码或设备编号不匹配，请重新扫码")
        _raise_bind_error(e)
    session.speaker = store.default_child_of_family(account["family_id"])
    session.pairing_until = 0.0
    runtime.send_json(bind["device_code"], {"type": "pairing.bound", "device_code": bind["device_code"]})

    default_child = store.default_child_of_family(account["family_id"])
    device = service._bound_device(bind) or {
        "device_id": bind["device_code"],
        "device_code": bind["device_code"],
        "child_id": default_child,
        "online": False,
        "scene": "offline",
        "bound_at": bind.get("bound_at"),
    }
    return ok({
        "family_id": account["family_id"],
        "child_id": default_child,
        "default_child_id": default_child,
        "device": device,
    }, msg="bound")


@router.get("/family/devices")
def list_devices(account: dict = Depends(current_account)):
    """家庭设备列表（设备页 / 多设备管理），每台带实时在线状态与当前场景。"""
    devices = service.devices_of_family(account["family_id"])
    return ok({
        "family_id": account["family_id"],
        "default_child_id": store.default_child_of_family(account["family_id"]),
        "total": len(devices),
        "devices": devices,
    })


@router.delete("/family/devices/{device_id}")
def unbind_device(device_id: str, account: dict = Depends(current_account)):
    try:
        store.unbind_device(account["family_id"], device_id)
    except ValueError as e:
        _raise_bind_error(e)
    runtime.disconnect(device_id)
    return ok({
        "family_id": account["family_id"],
        "child_id": store.default_child_of_family(account["family_id"]),
        "device_id": store.normalize_device_code(device_id),
        "unbound": True,
    }, msg="unbound")


# --------------------------------------------------------------------------
# 语音设置
# --------------------------------------------------------------------------
@router.get("/settings/voices")
def get_voices(child_id: str = "", account: dict = Depends(current_account)):
    """音色下拉数据源：不传 child_id 时取家庭默认孩子当前音色作为选中项。"""
    child_id = (child_id or "").strip() or store.default_child_of_family(account["family_id"])
    if child_id:
        _child_or_403(account, child_id)
    current = store.voice_settings(child_id) if child_id else {}
    voice_id = current.get("voice_id") or get_settings().doubao_tts_voice
    return ok({
        "child_id": child_id,
        "voice_id": voice_id,
        "speed": float(current.get("speed", 1.0)),
        "volume": int(current.get("volume", 70)),
        "voices": service.voices(voice_id),
    })


@router.put("/settings/voice")
def put_voice(body: dict, account: dict = Depends(current_account)):
    body = body or {}
    child_id = str(body.get("child_id") or "").strip()
    if not child_id:
        raise BizError(40001, "缺少 child_id")
    _child_or_403(account, child_id)

    current = store.voice_settings(child_id)
    voice_id = str(body.get("voice_id") or current.get("voice_id") or "").strip()
    allowed = {v["voice_id"] for v in service.voices(current.get("voice_id"))}
    if voice_id not in allowed:
        raise BizError(40001, "音色不在可选列表内")

    try:
        speed = float(body.get("speed", current.get("speed", 1.0)))
        volume = int(body.get("volume", current.get("volume", 70)))
    except (TypeError, ValueError):
        raise BizError(40001, "speed/volume 必须为数字")
    if not 0.5 <= speed <= 2.0:
        raise BizError(40001, "speed 范围为 0.5~2.0")
    if not 0 <= volume <= 100:
        raise BizError(40001, "volume 范围为 0~100")

    # 音量立即下发到在线设备；离线则只落库，设备下次上线由家长重新保存或主动调节
    code = store.normalize_device_code(str(body.get("device_code") or ""))
    device = store.binding_of_device(code) if code else None
    if code and (not device or device["family_id"] != account["family_id"]):
        raise BizError(40303, "请选择本家庭绑定的设备")
    saved = store.set_voice_settings(child_id, voice_id, speed, volume)
    volume_applied = False
    if device and runtime.is_online(code):
        volume_applied = runtime.send_volume(device["device_code"], volume)

    name = next((v["name"] for v in service.voices(voice_id) if v["voice_id"] == voice_id), "")
    return ok({
        "child_id": child_id,
        "voice_id": saved["voice_id"],
        "voice_name": name,
        "speed": float(saved["speed"]),
        "volume": int(saved["volume"]),
        "volume_applied": volume_applied,
    }, msg="updated")


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def _int(value, default: int, lo: int, hi: int, field: str) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise BizError(40001, f"{field} 必须为整数")
    if not lo <= n <= hi:
        raise BizError(40001, f"{field} 范围为 {lo}~{hi}")
    return n
