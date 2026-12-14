# ClbowAgent 智能语音对话系统

基于「语音识别 (ASR) + 大语言模型 (LLM) + 语音合成 (TTS)」的端到端语音交互系统，专为低延迟、高流畅度的实时语音对话场景设计。当前角色定位为英语学习精灵「少羽」，具备背单词、英语对话、讲故事、播放音乐等能力。

## 架构

```text
┌──────────────┐   PCM 音频流   ┌─────────────────────┐
│   硬件设备    │ ────────────> │   WebSocket 服务器    │
│ (ws63 星闪等) │ <──────────── │   (端口 8000)        │
└──────────────┘   PCM 音频流   └─────────────────────┘
                                       │
        ┌──────────────────────────────┼──────────────────────────────┐
        ▼                              ▼                              ▼
   ASR 语音识别                    LLM 对话 Agent                  TTS 语音合成
   · 本地 Sherpa-ONNX              · 豆包大模型（流式）              · 本地 Kokoro
   · 云端豆包 ASR V3              · 工具调用 + RAG 检索              · 云端豆包 TTS V3
```

## 功能特性

- **端到端语音闭环**：麦克风输入 → 语音识别 → AI 回复 → 语音播报，形成完整实时交互。
- **混合 ASR**：本地 Sherpa-ONNX 极低延迟，或火山引擎豆包流式 ASR 高精度，均支持中英混写与 VAD 断句。
- **混合 TTS**：本地 Kokoro 高保真离线合成，或云端豆包 Seed-TTS V3 仿真音色。
- **流式对话**：LLM 流式输出，按句号切分交给 TTS，实现首字即合成、极低响应延迟。
- **极简记忆**：内置字典列表管理对话历史，字节级长度拦截防溢出。
- **工具调用**：日期查询、天气查询、本地知识库检索 (RAG)、讲故事、播放音乐、批改作业等。
- **本地 RAG 知识库**：内置小学/初中英语教材的本地 TF-IDF 向量检索，无网络依赖、毫秒级响应。
- **WebSocket 实时流控**：16kHz 全双工音频流、半双工回音消除、防削波处理。

## 项目结构

```text
ClbowAgent/
├── src/
│   ├── core/                    # 配置与 LLM 客户端
│   │   ├── config.py            # 配置管理（读取 .env）
│   │   └── llm.py               # 豆包自定义 HTTP 客户端（流式/缓存/工具调用）
│   ├── agents/                  # 对话 Agent 与工具
│   │   ├── chat_agent.py        # 对话核心（记忆管理 + 流式输出）
│   │   ├── factory.py           # 工厂函数
│   │   ├── prompts.py           # 系统提示词（少羽角色设定）
│   │   ├── tools.py             # 内置工具（日期/天气/RAG）
│   │   ├── knowledge_base.py    # 本地 RAG 检索
│   │   ├── skill_loader.py      # 声明式技能加载器
│   │   ├── skills/              # 技能（讲故事/播放音乐/批改作业）
│   │   └── english_knowledge/   # 英语教材 PDF 与向量索引
│   ├── websocket/               # 音频与网络通信
│   │   ├── audio_server.py # WebSocket 服务器
│   │   ├── asr_engine.py        # ASR 与并发调度中枢
│   │   ├── asr_doubao.py        # 豆包 ASR 客户端
│   │   ├── tts_voice.py         # Kokoro 本地合成器
│   │   ├── tts_doubao.py        # 豆包 TTS 客户端
│   │   ├── control_protocol.py  # 设备状态协议（表情/时间同步）
│   │   └── models/              # 本地 ASR / TTS 模型
│   └── run_websocket.py         # 启动入口
├── .env.example                 # 环境变量样例
├── requirements.txt             # 依赖清单
└── pyproject.toml               # 项目配置
```

## 快速开始

### 1. 环境准备

```powershell
# 创建并激活虚拟环境（Python 3.11+）
py -3.12 -m venv .venv
.venv\Scripts\activate

# 安装依赖
pip install -r requirements.txt
```

### 2. 模型准备

- **ASR 模型（自动下载）**：首次启动时，若检测到本地 Sherpa-ONNX 模型不存在，会自动从 GitHub Releases 下载并解压到 `src/websocket/models/`。
- **TTS 模型（手动下载）**：需手动将 `kokoro-multi-lang-v1_1` 模型目录放置到 `src/websocket/models/kokoro-multi-lang-v1_1/`，目录下应包含 `model.onnx`、`voices.bin`、`tokens.txt`、`espeak-ng-data` 等文件。

### 3. 配置 `.env`

在项目根目录复制 `.env.example` 为 `.env`，填写相关配置（详见下方「配置说明」）。

### 4. 启动服务

```powershell
.venv\Scripts\activate
python -m src.run_websocket
```

服务启动后监听 `ws://0.0.0.0:8000`，等待硬件设备连接并推送音频数据。

## 配置说明

配置项通过 `.env` 文件管理（`src/core/config.py` 中的 `Settings` 类统一读取）。

### LLM

| 配置项 | 说明 | 默认值 |
| --- | --- | --- |
| `LLM_PROVIDER` | LLM 供应商 | `doubao` |
| `DOUBAO_API_KEY` | 豆包 API Key | - |
| `LLM_MODEL` | 自定义模型名（留空使用默认） | `doubao-1-5-lite-32k-250115` |

### 学生学段

| 配置项 | 说明 | 默认值 |
| --- | --- | --- |
| `STUDENT_STAGE` | 学段：`primary`（小学 3-6 年级）/ `junior_high`（初中 7-9 年级） | `primary` |

### TTS

| 配置项 | 说明 | 默认值 |
| --- | --- | --- |
| `ENABLE_DOUBAO_TTS` | 是否启用云端豆包 TTS（关闭时使用本地 Kokoro） | `False` |
| `DOUBAO_TTS_API_KEY` | 火山引擎 TTS API Key | - |
| `DOUBAO_TTS_RESOURCE_ID` | TTS 资源 ID | `seed-tts-2.0` |
| `DOUBAO_TTS_VOICE` | TTS 音色 | `zh_female_vv_uranus_bigtts` |

### ASR

| 配置项 | 说明 | 默认值 |
| --- | --- | --- |
| `ENABLE_DOUBAO_ASR` | 是否启用云端豆包 ASR（关闭时使用本地 Sherpa-ONNX） | `True` |
| `DOUBAO_ASR_APPID` | 豆包 ASR AppID | - |
| `DOUBAO_ASR_TOKEN` | 豆包 ASR Token | - |
| `DOUBAO_ASR_CLUSTER` | 豆包 ASR 集群 | `volc.bigasr.sauc.duration` |
| `DOUBAO_ASR_URL` | 豆包 ASR 接口地址 | `wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async` |
| `DOUBAO_ASR_LANGUAGE` | 识别语言（`en-US` 纯英文 / 空为中英混合） | - |

### 本地 ASR

| 配置项 | 说明 | 默认值 |
| --- | --- | --- |
| `LOCAL_ASR_MODEL` | 本地模型：`bilingual`（中英双语）/ `english`（纯英文） | `bilingual` |
| `SILENCE_CUTOFF_LEN` | 能量法 VAD 静音截止时长（秒） | `1.5` |

## 常见配置调整

- **修改 AI 角色设定**：编辑 `src/agents/prompts.py` 中的系统提示词。
- **调整对话记忆长度**：修改 `src/agents/chat_agent.py` 中 `ChatAgent` 的 `max_history_turns` 参数。
- **修改音频参数**：编辑 `src/websocket/audio_server.py` 开头的采样率、声道数、缓冲区大小等常量。

## License

MIT
