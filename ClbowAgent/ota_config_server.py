#!/usr/bin/env python3
"""OTA 配置服务器

xiaozhi-esp32 设备在启动时会向 OTA 服务器请求配置，
获取 WebSocket 服务器地址、认证 token、协议版本和固件升级信息。

本服务在 80 端口监听 HTTP 请求，返回 JSON 配置。
设备端通过 NVS 存储 websocket 配置（url/token/version）。

固件升级:
- 配置了 OTA_FIRMWARE_VERSION 时, 响应中带 firmware {version, url, force} 字段
- 设备端版本号低于该版本 (或 force=1) 时, 自动从 url 下载升级包并重启
- 升级包放置: firmware/ 目录下 (OTA_FIRMWARE_DIR), 文件名 xiaozhi-<version>.bin
- 下载地址: GET /firmware/<文件名>?t=<WS_AUTH_TOKEN> (配置了 token 时强制校验票据)
- 升级包必须是 idf.py build 产出的 build/xiaozhi.bin (app 分区镜像),
  不能用 merged-flash.bin (全量烧录镜像)

安全防护:
- 配置接口 Device-Id 请求头必须为合法 MAC 格式（固件天然携带，扫描器一般不带）
- 单 IP 每分钟限流（OTA_RATE_LIMIT_PER_MINUTE，默认 12 次）
- POST body 最大 16KB，Content-Length 非法直接拒绝
- 半开连接 10 秒超时 + 多线程处理（防单连接卡死全服务）
- 固件下载带目录穿越防护 + token 票据校验

用法:
    python ota_config_server.py [--host 0.0.0.0] [--port 80] [--ws-url ws://<IP>:8000/]

请在 .env 中配置 WEBSOCKET_URL / WS_AUTH_TOKEN / OTA_FIRMWARE_VERSION，或通过命令行参数指定。
"""
import argparse
import json
import os
import re
import shutil
import sys
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

from src.core.security import IpRateLimiter, is_valid_mac, token_equals

MAX_BODY_BYTES = 16 * 1024
_FIRMWARE_NAME_RE = re.compile(r'^[A-Za-z0-9._-]+$')


def get_ws_url():
    from src.core.config import get_settings
    settings = get_settings()
    host = settings.ws_host
    port = settings.ws_port
    return f"ws://0.0.0.0:{port}/".replace("0.0.0.0", _detect_lan_ip())


def _detect_lan_ip():
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _mask_token(token):
    if not token:
        return "(无)"
    if len(token) <= 8:
        return "****"
    return f"{token[:4]}...{token[-4:]}"


def _default_firmware_url(ws_url, ota_port, version, token):
    """从 ws_url 推导固件下载地址: ws://1.95.15.75:8000/ -> http://1.95.15.75/firmware/xiaozhi-<ver>.bin"""
    m = re.match(r'wss?://([^/:]+)', ws_url or '')
    host = m.group(1) if m else '127.0.0.1'
    port_part = '' if ota_port == 80 else f':{ota_port}'
    url = f'http://{host}{port_part}/firmware/xiaozhi-{version}.bin'
    if token:
        url += f'?t={token}'
    return url


class OTAConfigHandler(BaseHTTPRequestHandler):
    ws_url = None
    ws_token = ""
    ws_version = "1"
    request_timeout = 10
    rate_limiter = None
    firmware_version = ""
    firmware_url = ""
    firmware_force = 0
    firmware_dir = "firmware"

    def setup(self):
        super().setup()
        self.connection.settimeout(self.request_timeout)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (TimeoutError, ConnectionError, OSError):
            self.close_connection = True

    def _send_json(self, data, code=200):
        body = json.dumps(data, separators=(',', ':')).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_firmware(self, parsed):
        """固件升级包下载: GET /firmware/<文件名>?t=<token>"""
        ip = self.client_address[0]

        if self.ws_token:
            ticket = parse_qs(parsed.query).get("t", [""])[0]
            if not token_equals(ticket, self.ws_token):
                print(f"[防护] 固件下载票据错误: {ip} {parsed.path}")
                self._send_json({"error": "forbidden"}, code=403)
                return

        name = parsed.path[len('/firmware/'):]
        if not name or not _FIRMWARE_NAME_RE.match(name):
            print(f"[防护] 固件文件名非法: {ip} {parsed.path}")
            self._send_json({"error": "bad request"}, code=400)
            return

        base = os.path.realpath(self.firmware_dir)
        real = os.path.realpath(os.path.join(base, name))
        if not real.startswith(base + os.sep) or not os.path.isfile(real):
            self._send_json({"error": "not found"}, code=404)
            return

        size = os.path.getsize(real)
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Content-Length', str(size))
        self.end_headers()
        print(f"[固件] {ip} 下载 {name} ({size} 字节)")
        with open(real, 'rb') as f:
            shutil.copyfileobj(f, self.wfile, 64 * 1024)

    def do_POST(self):
        try:
            length = int(self.headers.get('Content-Length', 0) or 0)
        except (TypeError, ValueError):
            self._send_json({"error": "bad request"}, code=400)
            return
        if length > MAX_BODY_BYTES:
            self._send_json({"error": "payload too large"}, code=413)
            return
        if length:
            self.rfile.read(length)
        self.do_GET()

    def do_GET(self):
        ip = self.client_address[0]

        if self.rate_limiter is not None and not self.rate_limiter.allow(ip):
            print(f"[防护] OTA 限流: {ip} 请求过于频繁")
            self._send_json({"error": "too many requests"}, code=429)
            return

        parsed = urlparse(self.path)

        # 固件下载接口: 设备下载时无 Device-Id 头, 用票据校验替代
        if parsed.path.startswith('/firmware/'):
            self._send_firmware(parsed)
            return

        device_id = self.headers.get("Device-Id", "")
        if not is_valid_mac(device_id):
            print(f"[防护] OTA 拒绝: {ip} Device-Id 格式非法 ({device_id or '缺失'})")
            self._send_json({"error": "invalid device"}, code=403)
            return

        if parsed.path == '/' or parsed.path == '/ota' or parsed.path.endswith('config'):
            config = {
                "websocket": {
                    "url": self.ws_url,
                    "token": self.ws_token,
                    "version": self.ws_version
                }
            }
            if self.firmware_version:
                config["firmware"] = {
                    "version": self.firmware_version,
                    "url": self.firmware_url,
                    "force": self.firmware_force
                }
            print(f"[OTA] {ip} 设备 {device_id} 请求配置 -> {self.ws_url}"
                  + (f" (固件 {self.firmware_version})" if self.firmware_version else ""))
            self._send_json(config)
        else:
            self._send_json({"error": "not found"}, code=404)

    def log_message(self, format, *args):
        pass


def main():
    from src.core.config import get_settings

    parser = argparse.ArgumentParser(description='xiaozhi-esp32 OTA 配置服务器')
    parser.add_argument('--host', default='0.0.0.0', help='监听地址 (默认 0.0.0.0)')
    parser.add_argument('--port', type=int, default=80, help='监听端口 (默认 80)')
    parser.add_argument('--ws-url', default=None, help='WebSocket 服务器地址 (默认自动检测)')
    parser.add_argument('--ws-token', default=None, help='WebSocket 认证 token (默认读 .env 的 WS_AUTH_TOKEN)')
    parser.add_argument('--ws-version', default='1', help='协议版本')
    args = parser.parse_args()

    settings = get_settings()
    ws_url = args.ws_url or get_ws_url()
    ws_token = args.ws_token if args.ws_token is not None else settings.ws_auth_token

    firmware_url = settings.ota_firmware_url or _default_firmware_url(
        ws_url, args.port, settings.ota_firmware_version, ws_token)

    OTAConfigHandler.ws_url = ws_url
    OTAConfigHandler.ws_token = ws_token
    OTAConfigHandler.ws_version = args.ws_version
    OTAConfigHandler.rate_limiter = IpRateLimiter(
        max_per_window=settings.ota_rate_limit_per_minute, window_seconds=60.0)
    OTAConfigHandler.firmware_version = settings.ota_firmware_version
    OTAConfigHandler.firmware_url = firmware_url
    OTAConfigHandler.firmware_force = settings.ota_firmware_force
    OTAConfigHandler.firmware_dir = settings.ota_firmware_dir

    print(f"OTA 配置服务器启动: http://{args.host}:{args.port}")
    print(f"  WebSocket URL: {ws_url}")
    print(f"  Token: {_mask_token(ws_token)}")
    print(f"  Protocol Version: {args.ws_version}")
    print(f"  限流: {settings.ota_rate_limit_per_minute} 次/分钟/IP")
    if settings.ota_firmware_version:
        print(f"  固件升级: {settings.ota_firmware_version} (force={settings.ota_firmware_force})")
        print(f"  固件下载: {firmware_url}")
        print(f"  升级包目录: {os.path.realpath(settings.ota_firmware_dir)}")
    else:
        print("  固件升级: 未配置 (OTA_FIRMWARE_VERSION 为空, 不推送升级)")
    print(f"设备请求 http://<本机IP>:{args.port}/ 即可获取配置")

    server = ThreadingHTTPServer((args.host, args.port), OTAConfigHandler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nOTA 配置服务器已停止")
        server.server_close()


if __name__ == "__main__":
    main()