"""对外 HTTP 接口层（【P0-1】）—— 供小程序 / 家长端 / 调试读取学习数据

设计原则：
- 只做"数据面"：读写 data/study 下的每日计划 / 词表 / 听写记录，以及按说话人隔离的对话记忆。
- 复用 src.study.store 的现成接口（它已带原子写与字段白名单），不在这里重写数据逻辑。
- 与 WebSocket 语音服务同进程并存：由 audio_INMP441_Server.main() 以 asyncio 任务拉起，
  HTTP 起不来也不影响语音主链路。
- 监听端口 / 鉴权取自 config：api_host / api_port（默认 8111）/ require_auth / api_key。

接口一览（前缀 /api）：
  GET  /api/health                    健康检查
  GET  /api/textbooks                 枚举现有教材与年级
  GET  /api/plan/{speaker}            读每日学习计划
  PUT  /api/plan/{speaker}            改每日学习计划（只认白名单字段）
  GET  /api/wordlist/{textbook}/{grade}  读教材词表
  GET  /api/today/{speaker}           取"今天要听写的词"（计划 + 词）
  GET  /api/records/{speaker}?date=   读某人某天的听写记录（默认今天）
  POST /api/records/{speaker}         追加一条听写记录
  GET  /api/report/{speaker}?days=7   近 N 天学习报告（活跃天数 / 听写词数）
  GET  /api/memory/{speaker}          读某人最近的对话记忆

设备侧接口（无 /api 前缀，xiaozhi 固件原生路径）：
  GET|POST /xiaozhi/ota               开机取配置（带 IP 限流 + Device-Id MAC 校验）
  GET      /firmware/{name}?t=        固件包下载（文件名白名单 + 目录穿越防护 + 票据校验）
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from src.core.config import get_settings
from src.core.security import IpRateLimiter, is_valid_mac, token_equals
from src.parent import audit, device_identity
from src.parent.routes import BizError
from src.parent.routes import router as parent_router
from src.parent.audio_dictation import router as dictation_router
from src.study import store

app = FastAPI(title="精灵桌宠 HTTP 接口", version="0.1.0")

# OTA 入口防护参数
MAX_OTA_BODY_BYTES = 16 * 1024          # 配置接口 body 上限（固件只发小段 JSON）
_FIRMWARE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# 单 IP 限流器在首次请求时按配置创建（配置是懒加载的，模块导入期读不到）
_ota_limiter: IpRateLimiter | None = None


def _get_ota_limiter() -> IpRateLimiter:
    global _ota_limiter
    if _ota_limiter is None:
        _ota_limiter = IpRateLimiter(get_settings().ota_rate_limit_per_minute)
    return _ota_limiter

# 小程序 / 网页调试跨域
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


# 家长端接口统一包络：业务错误也回 HTTP 200，小程序只按 code 分支
app.include_router(parent_router)
app.include_router(dictation_router)

# --------------------------------------------------------------------------
# 家长端接口防护：单 IP 限流 + 审计日志
# --------------------------------------------------------------------------
_PARENT_PREFIXES = ("/auth/", "/family", "/children/", "/study/", "/settings/")
_parent_limiter: IpRateLimiter | None = None


def _get_parent_limiter() -> IpRateLimiter:
    global _parent_limiter
    if _parent_limiter is None:
        _parent_limiter = IpRateLimiter(get_settings().parent_rate_limit_per_minute)
    return _parent_limiter


@app.middleware("http")
async def _parent_guard(request: Request, call_next):
    path = request.url.path
    if not path.startswith(_PARENT_PREFIXES):
        return await call_next(request)

    ip = request.client.host if request.client else "unknown"
    started = audit.now_ms()
    if not _get_parent_limiter().allow(ip):
        status = 42901
        if get_settings().parent_audit_log:
            audit.record(ip, "", request.method, path, status, audit.now_ms() - started)
        return JSONResponse(
            status_code=200,
            content={"code": 42901, "msg": "请求过于频繁，请稍后再试", "data": {}},
        )

    response = await call_next(request)
    if get_settings().parent_audit_log:
        account_id = getattr(request.state, "account_id", "")
        audit.record(ip, account_id, request.method, path, response.status_code, audit.now_ms() - started)
    return response


@app.exception_handler(BizError)
async def _biz_error_handler(_request: Request, exc: BizError):
    return JSONResponse(status_code=200, content={"code": exc.code, "msg": exc.msg, "data": {}})


@app.exception_handler(RequestValidationError)
async def _validation_handler(_request: Request, exc: RequestValidationError):
    first = (exc.errors() or [{}])[0]
    loc = ".".join(str(x) for x in first.get("loc", []) if x not in ("body", "query"))
    msg = f"参数错误: {loc} {first.get('msg', '')}".strip()
    return JSONResponse(status_code=200, content={"code": 40001, "msg": msg, "data": {}})


def require_api_key(x_api_key: str | None = Header(default=None)):
    """require_auth=True 时校验请求头 X-API-Key；默认关闭，直接放行。"""
    s = get_settings()
    if s.require_auth:
        if not s.api_key or x_api_key != s.api_key:
            raise HTTPException(status_code=401, detail="无效或缺失的 X-API-Key")
    return True


# --------------------------------------------------------------------------
# 基础
# --------------------------------------------------------------------------
@app.get("/api/health")
def health():
    """健康检查：小程序/运维探活用"""
    return {"status": "ok", "service": "clbow-http", "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


# --------------------------------------------------------------------------
# xiaozhi 固件 "最小 OTA 桩"（仅供新骨架固件联调使用）
# --------------------------------------------------------------------------
def _default_firmware_url(request: Request, version: str, token: str) -> str:
    """按本次请求的 Host 拼固件下载地址：设备既然能用这个地址找到 OTA，就一定也能下载包。"""
    s = get_settings()
    if s.ota_firmware_url:
        return s.ota_firmware_url
    host = request.headers.get("host") or f"127.0.0.1:{s.api_port}"
    url = f"http://{host}/firmware/xiaozhi-{version}.bin"
    if token:
        url += f"?t={token}"
    return url


def _xiaozhi_ota_payload(request: Request) -> dict:
    """构造 OTA 应答。

    官方云会返回 activation.code，让固件进入「等待激活」流程（固件会卡在
    Activating 循环里、永远到不了待机态）。本桩刻意**不返回** activation.code
    与 activation.challenge，固件收到即判定「无需激活」，随即进入待机态
    （kDeviceStateIdle），本地唤醒引擎才会初始化。

    字段说明：
    - server_time：给固件对时（东八区 480 分钟）。
    - firmware：默认只给版本号、**不给 url** —— ota.cc 只有在 version 与 url 同时
      存在时才判「有新版本」，故默认不会触发 OTA 升级；配置了 OTA_FIRMWARE_VERSION
      才补 url/force，进入真正的升级流程。
    - websocket：固件据此选择 WebSocket 协议并记住语音通道地址；host 取自本次
      请求的 Host 头（设备既然用这个地址找到了 OTA，就一定也能用同一地址连语音），
      端口取 WS_PORT 配置。
    """
    s = get_settings()
    host = (request.headers.get("host") or "").split(":")[0] or "127.0.0.1"
    firmware: dict = {"version": "2.5.0"}
    if s.ota_firmware_version:
        firmware = {
            "version": s.ota_firmware_version,
            "url": _default_firmware_url(request, s.ota_firmware_version, s.ws_auth_token),
            "force": s.ota_firmware_force,
        }
    return {
        "server_time": {
            "timestamp": int(time.time() * 1000),
            "timezone_offset": 480,
        },
        "firmware": firmware,
        "websocket": {
            "url": f"ws://{host}:{s.ws_port}/xiaozhi/v1/",
            "token": "",
            "version": 1,
        },
    }


@app.api_route("/xiaozhi/ota/", methods=["GET", "POST"])
@app.api_route("/xiaozhi/ota", methods=["GET", "POST"])
def xiaozhi_ota(request: Request):
    """xiaozhi 固件开机版本检查入口（同时接受带/不带尾斜杠，避免 307 重定向）。

    三道防护（对应 ota_config_server 的同款加固）：
    1. 单 IP 每分钟限流（OTA_RATE_LIMIT_PER_MINUTE，默认 12 次）
    2. body 上限 16KB（Content-Length 非法直接拒）
    3. Device-Id 必须是合法 MAC（固件天然携带，扫描器一般不带）
    """
    ip = request.client.host if request.client else "unknown"

    if not _get_ota_limiter().allow(ip):
        print(f"[防护] OTA 限流: {ip} 请求过于频繁")
        raise HTTPException(status_code=429, detail="too many requests")

    try:
        length = int(request.headers.get("content-length") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="bad content-length")
    if length > MAX_OTA_BODY_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")

    device_id = request.headers.get("Device-Id", "")
    if not is_valid_mac(device_id):
        print(f"[防护] OTA 拒绝: {ip} Device-Id 格式非法 ({device_id or '缺失'})")
        raise HTTPException(status_code=403, detail="invalid device")

    identity = device_identity.credential(device_id)
    if identity:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if not _device_secure(request) or not device_identity.authenticate(
                device_id, request.headers.get("Client-Id", ""), token):
            raise HTTPException(status_code=403, detail="device authentication required")
        payload = _xiaozhi_ota_payload(request)
        payload["websocket"] = {"url": identity["ws_url"], "version": 1}
        return payload
    return _xiaozhi_ota_payload(request)


def _device_secure(request: Request) -> bool:
    ip = request.client.host if request.client else ""
    return device_identity.secure_transport(
        request.url.scheme == "https", ip, request.headers.get("x-forwarded-proto", ""),
        get_settings().device_allow_insecure_transport)


@app.api_route("/devices/provision", methods=["POST"])
def provision_device(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    ip = request.client.host if request.client else "unknown"
    if not _device_secure(request) or not _get_ota_limiter().allow(ip):
        raise HTTPException(status_code=403, detail="enrollment denied")
    try:
        identity, secret = device_identity.enroll(
            request.headers.get("Device-Id", ""), request.headers.get("Client-Id", ""),
            request.headers.get("X-Enrollment-Token", ""))
    except ValueError:
        raise HTTPException(status_code=403, detail="enrollment denied")
    payload = _xiaozhi_ota_payload(request)
    payload["websocket"] = {"url": identity["ws_url"], "token": secret, "version": 1}
    payload["device_auth"] = {"ota_url": identity["ota_url"]}
    payload["firmware"] = {"version": "2.5.0"}
    return payload


@app.get("/firmware/{name}")
def download_firmware(name: str, t: str = Query(default=""), request: Request = None):
    """固件包下载：设备下载时无 Device-Id 头，用票据 token 校验替代。

    - 文件名白名单（字母/数字/点/下划线/连字符）挡掉目录穿越
    - realpath 前缀校验再兜一层，确保只能取到 firmware 目录内的文件
    """
    ip = request.client.host if request is not None and request.client else "unknown"
    s = get_settings()

    if s.ws_auth_token and not token_equals(t, s.ws_auth_token):
        print(f"[防护] 固件下载票据错误: {ip} {name}")
        raise HTTPException(status_code=403, detail="forbidden")

    if not name or not _FIRMWARE_NAME_RE.match(name):
        print(f"[防护] 固件文件名非法: {ip} {name}")
        raise HTTPException(status_code=400, detail="bad request")

    base = Path(s.ota_firmware_dir).resolve()
    real = (base / name).resolve()
    if base not in real.parents or not real.is_file():
        raise HTTPException(status_code=404, detail="not found")

    print(f"[固件] {ip} 下载 {name} ({real.stat().st_size} 字节)")
    return FileResponse(str(real), media_type="application/octet-stream", filename=name)


@app.get("/api/textbooks")
def textbooks(_authed=Depends(require_api_key)):
    """枚举 data/study/wordlists 下实际存在的教材与年级"""
    root = store.STUDY_DIR / "wordlists"
    out = []
    if root.exists():
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            grades = sorted(int(p.stem) for p in d.glob("*.json") if p.stem.isdigit())
            out.append({"textbook": d.name, "grades": grades})
    return {"textbooks": out}


# --------------------------------------------------------------------------
# 每日计划
# --------------------------------------------------------------------------
@app.get("/api/plan/{speaker}")
def get_plan(speaker: str, _authed=Depends(require_api_key)):
    """读某人的每日学习计划（没存过则返回默认计划）"""
    return store.load_plan(speaker)


@app.put("/api/plan/{speaker}")
def put_plan(speaker: str, body: dict, _authed=Depends(require_api_key)):
    """改某人的每日学习计划（教材 / 年级 / 每日词数 / 顺序 / 单元）"""
    return store.save_plan(speaker, body)


# --------------------------------------------------------------------------
# 词表 / 今天的词
# --------------------------------------------------------------------------
@app.get("/api/wordlist/{textbook}/{grade}")
def get_wordlist(textbook: str, grade: int, _authed=Depends(require_api_key)):
    """读教材词表（按单元分组）"""
    units = store.load_wordlist(textbook, grade)
    count = sum(len(u.get("words", []) or []) for u in units)
    return {"textbook": textbook, "grade": grade, "units": units, "count": count}


@app.get("/api/today/{speaker}")
def get_today(speaker: str, _authed=Depends(require_api_key)):
    """取"今天要听写的词"：按计划挑词，供小程序展示/拍照比对"""
    plan, words = store.build_daily_words(speaker)
    return {"plan": plan, "words": words, "count": len(words)}


# --------------------------------------------------------------------------
# 听写记录 / 学习报告
# --------------------------------------------------------------------------
@app.get("/api/records/{speaker}")
def get_records(
    speaker: str,
    date: str | None = Query(default=None, description="YYYY-MM-DD，默认今天"),
    _authed=Depends(require_api_key),
):
    """读某人某天的听写记录"""
    return store.load_record(speaker, date or _today())


@app.post("/api/records/{speaker}")
def post_record(speaker: str, body: dict, _authed=Depends(require_api_key)):
    """追加一条听写记录（供外部系统/小程序补写；write 走原子写）"""
    store.append_record(speaker, body)
    return {"ok": True, "speaker": speaker, "date": body.get("date") or _today()}


@app.get("/api/report/{speaker}")
def get_report(
    speaker: str,
    days: int = Query(default=7, ge=1, le=90),
    _authed=Depends(require_api_key),
):
    """近 N 天学习报告：活跃天数、听写词数、每日明细"""
    end = datetime.now().date()
    start = end - timedelta(days=days - 1)

    items = []
    for d in store.list_record_dates(speaker):
        try:
            day = datetime.strptime(d, "%Y-%m-%d").date()
        except ValueError:
            continue
        if day < start:
            continue
        rec = store.load_record(speaker, d)
        words = sum(len(s.get("words", []) or []) for s in rec.get("sessions", []))
        items.append({"date": d, "sessions": len(rec.get("sessions", [])), "words": words})

    return {
        "speaker": speaker,
        "days": days,
        "active_days": len(items),
        "total_words": sum(i["words"] for i in items),
        "dates": items,
    }


# --------------------------------------------------------------------------
# 对话记忆
# --------------------------------------------------------------------------
@app.get("/api/memory/{speaker}")
def get_memory(speaker: str, _authed=Depends(require_api_key)):
    """读某人最近的对话记忆（延迟导入：避免单独跑 HTTP 时加载整条 ASR 依赖链）"""
    try:
        from src.websocket.asr_engine import hist_load
    except Exception as e:  # 依赖缺失时不影响其余接口
        raise HTTPException(status_code=503, detail=f"记忆模块不可用: {e}")
    msgs = hist_load(speaker)
    return {"speaker": speaker, "count": len(msgs), "messages": msgs}


# --------------------------------------------------------------------------
# 启动挂载（供 WebSocket 主服务的 asyncio 事件循环调用）
# --------------------------------------------------------------------------
async def start_http_server(host: str | None = None, port: int | None = None):
    """在已有 asyncio 事件循环里拉起 uvicorn（同进程并存，不抢 Ctrl+C 信号）。"""
    import uvicorn

    s = get_settings()
    config = uvicorn.Config(
        app,
        host=host or s.api_host,
        port=port or s.api_port,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # 信号交给主服务，避免与 WebSocket 主循环抢
    try:
        await server.serve()
    except Exception as e:
        print(f"[HTTP] 服务异常退出: {e}")