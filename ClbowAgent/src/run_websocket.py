import os
import sys
import asyncio

# 将项目根目录添加到 sys.path 中，以便支持导入 asr_faster_whisper 以及 src 下的模块
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from src.websocket.audio_server import main

if __name__ == "__main__":
    print("从 run_websocket.py 启动 WebSocket 服务...")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nWebSocket 服务已停止。")
