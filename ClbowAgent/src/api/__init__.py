"""对外 HTTP 接口层（【P0-1】）

用途：给小程序 / 家长端 / 网页调试提供读写学习数据的 HTTP 接口。
- 与 WebSocket 语音服务（端口 8000）**同进程并存**，由 audio_INMP441_Server.main() 拉起；
  HTTP 起不来不影响语音主链路。
- 监听端口 / 鉴权取自 src.core.config：api_host / api_port（默认 8111）/ require_auth / api_key。
- 数据读写全部复用 src.study.store（原子写 + 字段白名单），本层不重复造数据逻辑。
"""