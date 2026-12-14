# ClbowAgent 智能语音系统开发说明文档

## 项目概述

ClbowAgent 是一个专注于极低延迟、高流畅度的端到端语音交互系统。系统精简了复杂的 Web API 和冗杂的多 Agent 路由体系，专注于“听、想、说”的闭环实时通信。

目前的系统化身为英语学习精灵“少羽”，具备背单词、练语法、讲英语故事等能力。

### 核心功能

**1. ASR (语音识别)**
- **引擎**：支持本地 `Sherpa-ONNX` 与 云端 `火山引擎豆包实时 ASR`。
- **机制**：默认通过火山引擎的 VAD 机制进行高精准端点检测和静音截断，将麦克风持续流式获取的 PCM 音频转换为文字，支持中英双语极速识别。

**2. 智能对话 (Chat Agent)**
- **极简架构**：跳过 LangGraph/ReAct 复杂推理链，直接使用原生字典列表 `[{"role": "user", "content": ...}]` 作为记忆体。
- **流式输出**：大模型接收文本后立即发起流式输出，逐字将结果交给合成器。
- **自动截断**：内存自动维护最近 10 轮对话历史，防止 Token 溢出引发的延迟或报错。

**3. TTS (语音合成)**
- **引擎**：支持本地 `Kokoro-multi-lang-v1.1` 或 云端 `火山引擎豆包 TTS`。
- **机制**：可离线或云端运行。接收到大模型生成的中文标点后触发句子级流式合成。音频分片 (4096 bytes) 实时通过 WebSocket 下发至硬件，零网络等待时间。

**4. MCP 工具与拓展技能**
- **天气查询**：大模型调用 `get_weather` 函数，底层强制采用公制与中文数据 (`wttr.in`) 彻底消除大模型的数据幻觉。
- **日期时间**：通过 `get_date` 工具精准同步物理世界的当地时间。
- **音乐播放**：当用户点歌时，触发 `play_music` 工具。通过特殊的 `[ACTION:PLAY_MUSIC:...]` 标签强制接管回复流，跳过大模型二次润色，做到指令极速响应。具备本地 `music/` 目录扫描能力，可进行网络流与本地文件的无缝兜底播放。

**5. WebSocket 实时通信与流控**
- **协议兼容**：支持接收 ws63星闪模块 及 WS63 INMP441 发送的 16-bit 单声道 32kHz 音频流。
- **工业级平滑流控**：采用漏桶算法 (Token Bucket) 保证 16kHz 数据以恒定略超前的速率下发，免疫 Windows 时钟精度缺陷和网络抖动带来的硬件 DMA 杂音。
- **防破音机制**：发包前通过 Numpy 对音频施加数字衰减（音乐 30%，TTS 40%），根绝开发板小喇叭产生的物理削波失真。
- **半双工控制**：当系统正在思考或语音播报时，会自动拦截麦克风的环境回音，必须等待队列彻底发完且静音 1 秒后才会重新打开麦克风。

## 快速部署指南

1. **克隆项目与创建环境**
```bash
git clone https://gitee.com/huangbing/clbow-agent.git
cd clbow-agent

conda create -n clbow-agent python=3.12
conda activate clbow-agent
```

2. **安装依赖**
```bash
pip install -r requirements.txt
pip install torch --index-url https://download.pytorch.org/whl/cpu
```

3. **配置 TTS 模型**
必须确保 `kokoro-multi-lang-v1_1` 模型文件夹放置在 `src/websocket/models/` 目录下。该模型包含了高音质的双语合成所需的 `.onnx` 和 `voices.bin` 文件。

4. **运行服务**
```bash
python -m src.run_websocket
```

## 核心工作流解析

为了帮助开发者快速掌握项目的核心调用链，请参考以下执行流程：

1. **`audio_server.py` (WebSocket 接收)**
   - 持续接收字节流，检测声音振幅。
   - 启用本地 ASR 时依赖神经网络端点检测，启用云端时依赖豆包 VAD。
   - 将麦克风输入的 PCM chunk 异步推送到 `asr_doubao.py` 流或本地流。

2. **`asr_engine.py` (中央调度器)**
   - 根据 `.env` 判断启用哪种 ASR 与 TTS 引擎。
   - 接收 ASR 的识别文本后，调用大语言模型 `chat_agent.stream()`。
   - 遇到标点符号时，截断句子推入 TTS 合成，同时继续拉取 LLM 字符。

3. **`chat_agent.py` (对话逻辑)**
   - 根据用户输入，拼接内部保存的 `messages` 历史列表。
   - 调用大语言模型的接口获取回复。
   - 在对话结束后执行 `_trim_history()` 截断历史数据。

4. **`tts_voice.py` / `tts_doubao.py` (合成器)**
   - 接收到单个中文或英文句子。
   - 调用本地引擎或建立 WebSocket 连接请求豆包 V3 API。
   - 转换为 16-bit int 类型，按照指定的 `OUTPUT_SAMPLE_RATE` (16kHz) 通过回调函数塞进 WebSocket 发送队列发给客户端硬件。

## 常见问题与扩展

### 如何修改 AI 角色设定？
请直接编辑 `src/agents/prompts.py` 中的 `CHAT_SYSTEM_PROMPT`。当前的设定是英语学习精灵“少羽”，你可以根据需要调整身份认知、技能、交互原则等，这会直接改变大模型回复的语气和内容。

### 如何调整记忆长短？
在 `src/agents/factory.py` 创建 `ChatAgent` 时，可以通过传递参数或直接修改 `chat_agent.py` 的 `max_history_turns=10` 来增加或减少对话记忆的轮数。

### 如何修改音频参数？
在 `audio_server.py` 开头有核心常量配置：
- `SAMPLE_RATE = 32000`：接收硬件的音频采样率
- `SILENCE_THRESHOLD = 500`：底噪过滤阈值，太低容易收到杂音，太高容易漏字。
- `SILENCE_DURATION = 12`：断句判定时长，数值越大允许用户说话时停顿越久。

### 如何优化云端火山 ASR 识别精度与响应速度？
在 `.env` 文件中，可以通过以下参数对豆包 ASR 进行精细化调优：
- `DOUBAO_ASR_URL=wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async`：使用增量异步回调接口，大幅降低网络交互频率和带宽消耗，极大优化首字与尾字传输延迟。
- `DOUBAO_ASR_ENABLE_NONSTREAM=True`：开启二遍识别。当检测到整句结束（VAD 判停）时，服务端将调用高精度非流式大模型对整句话进行二次纠错与润色，显著提高识别精度并杜绝丢字丢音现象。
- `DOUBAO_ASR_END_WINDOW_SIZE=600`：VAD 强制判停时长（毫秒）。当检测到静音时长超过该值时自动断句并提交给 AI。推荐设在 500ms - 800ms 之间以平衡交互连贯性与断句速度。
