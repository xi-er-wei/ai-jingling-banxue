# AI 精灵伴学 · 华为ICT大赛参赛作品源码

> **参赛仓库（GitHub）：`https://github.com/xi-er-wei/ai-jingling-banxue`**　默认分支 `main` 即「AI 精灵伴学」完整改造版源码；镜像仓库 gitcode：`https://gitcode.com/qq_20688111/xiaozhi-master`（参赛代码在 `dev-ours` 分支）。`master` / `dev` 是上游小智固件原版，请勿用原版复现本作品。

## 作品与队伍信息

| 项 | 内容 |
|---|---|
| 作品名称 | AI 精灵伴学——会主动找孩子练英语的桌面 AI 伙伴 |
| 参赛赛事 | 第十一届华为 ICT 大赛 · 创新赛 · **赛题1：基于华为云产品打造 AI 创新应用** |
| 学校 / 队伍 | 沈阳工学院 · 欢乐斗地组 |
| 队长 | 胡纯玮（2024 级通信工程，19821962635） |
| 队员 | 黄祎婷（2024 级电气工程及其自动化）、贾欣冉（2025 级电子信息工程） |
| 指导老师 | 王重阳 |
| 核心能力 | 红外感应主动开口 · 英语听说闭环 · 遗忘曲线复习（0/1/2/4/7/15 天） · 声纹认人 · 家长端审计脱敏 · 8 位临时配对码 |

## 华为云技术落地

- **码道 CodeArts**：需求理解 / 代码生成 / 问题修复 / 项目构建 / 部署上线五环节均有产出物。
- **华为云 ECS**：`124.70.110.112`（Ubuntu 22.04）+ frp 中转，公网语音链路中位时延 195ms。
- **RDS / DCS / MaaS**：`core/config.py` 已支持多供应商与自定义 base_url；RDS for MySQL、DCS Redis 接入改造（自动建表 / 连接自愈 / 失败降级 / 会话镜像）已实现，实例按成本决策未常驻开通，`.env` 一行开关可切换。
- **数据集**：人教版英语 7 册 → 598 个分块、8,623 条词表，`CHUNK_SIZE=1000`，doc id = sha256 幂等。

## 目录结构（参赛代码）

```
ai-jingling-banxue/  (GitHub 默认分支 main)
├── ClbowAgent/                    # Python 服务端
│   ├── src/
│   │   ├── websocket/             # 语音链路：audio_server / ASR / TTS / opus
│   │   ├── study/                 # 学习闭环：srs 遗忘曲线 / judge 判分 / word_card 词卡 / story 故事
│   │   ├── parent/                # 家长端：routes / audit 脱敏 / device_identity 配对码
│   │   ├── agents/                # 智能体：english_knowledge 索引 / skills / prompts
│   │   ├── api/                   # HTTP 数据接口（8111）
│   │   └── core/config.py         # 配置（华为云 MaaS / RDS / DCS 开关）
│   ├── ota_config_server.py       # OTA 配置下发
│   └── requirements.txt
├── xiaozhi-esp32/                 # ESP32-S3 端侧固件（ESP-IDF C/C++）
├── 技术设计文档（见 project 目录）
└── README.md
```

> **大二进制资源说明**：`knowledge_index.json`（数据集索引）、教材 PDF、音乐 mp3、固件 bin 等较大二进制文件因单文件大小限制未含在本仓库；完整版本见 gitcode 镜像 `dev-ours` 分支。数据集索引可由 `build_index.py` 从教材 PDF 重新生成，音乐为可选功能，均不影响核心学习闭环复现。

## 快速复现（先看这一节）

1. `cd ClbowAgent && pip install -r requirements.txt`
2. 复制 `.env.example` 为 `.env`，填入 ASR/TTS/LLM 的 API 密钥（**切勿提交 .env**）
3. `python -m src.websocket.audio_server` 启动语音服务（0.0.0.0:8000）
4. `python -m src.api.app` 启动数据接口（0.0.0.0:8111）
5. 固件：`cd xiaozhi-esp32 && idf.py build flash monitor`
6. 设备与服务端同局域网，OTA 指向服务端地址即可连上

> 完整协议、启动流程与配置说明见本文后半部分（原 Xiaozhi 说明，技术细节仍适用）。

---

# Xiaozhi 语音助手

ESP32 端侧语音助手固件 + Python 服务端的完整系统。

## 目录结构

```
xiaozhi-master/
├── ClbowAgent/          # Python 服务端（WebSocket 音频服务器 + OTA 配置服务器）
│   ├── src/
│   │   ├── websocket/
│   │   │   ├── audio_server.py  # WebSocket 音频服务器（核心）
│   │   │   ├── opus_codec.py            # Opus 编解码模块
│   │   │   ├── control_protocol.py      # 控制消息协议
│   │   │   ├── asr_engine.py            # ASR/TTS 调度引擎
│   │   │   └── tts_doubao.py            # 豆包云端 TTS
│   │   ├── core/config.py               # 配置管理
│   │   └── agents/                      # LLM 对话代理
│   ├── ota_config_server.py             # OTA 配置服务器（下发 WebSocket 地址）
│   ├── .env                             # API 密钥等环境变量
│   ├── requirements.txt                 # Python 依赖
│   └── .venv/                           # Python 虚拟环境
├── xiaozhi-esp32/       # ESP32 端侧固件（ESP-IDF C/C++）
│   ├── main/
│   │   ├── protocols/websocket_protocol.cc  # WebSocket 协议实现
│   │   ├── ota.cc                           # OTA 配置请求
│   │   └── application.cc                   # 主逻辑
│   └── sdkconfig                            # 编译配置（含 OTA_URL）
└── README.md
```

## 系统架构

```
┌─────────────────┐         HTTP (80端口)          ┌──────────────────────┐
│                 │ ──────────────────────────────> │  OTA 配置服务器      │
│  ESP32 设备     │ <── {"websocket":{"url":...}} ─ │  ota_config_server   │
│  (xiaozhi-esp32)│                                 └──────────────────────┘
│                 │
│                 │      WebSocket (8000端口)       ┌──────────────────────┐
│                 │ ──── hello 握手 ──────────────> │  WebSocket 音频服务器 │
│  Opus 编码音频  │ <── hello 响应 ─────────────── │  audio_server│
│  唤醒/录音/播放 │ ──── Opus 二进制帧 ──────────> │                      │
│                 │ <── Opus 二进制帧 + 控制消息 ── │  ASR → LLM → TTS     │
└─────────────────┘                                 └──────────────────────┘
```

**数据流**：设备录音 → Opus 编码 → WebSocket → 服务端 Opus 解码 → ASR 识别 → LLM 生成回复 → TTS 合成语音 → Opus 编码 → WebSocket → 设备播放

## 服务端启动流程

### 前置条件

1. Python 虚拟环境已创建（`.venv/`）
2. 依赖已安装：`pip install -r requirements.txt`
3. Opus 原生库已就位（Windows 下 `opus.dll` 已复制到 `.venv/Scripts/`）
4. `.env` 文件已配置 API 密钥（豆包 ASR/TTS、LLM 等）

### 第一步：启动 WebSocket 音频服务器

```bash
cd ClbowAgent
.venv/Scripts/python.exe -m src.websocket.audio_server
```

启动后监听 `0.0.0.0:8000`，等待设备连接。

### 第二步：启动 OTA 配置服务器

另开一个终端：

```bash
cd ClbowAgent
.venv/Scripts/python.exe ota_config_server.py --ws-url ws://<电脑IP>:8000/
```

- `<电脑IP>` 替换为电脑在当前局域网中的 IP（如 `192.168.43.5`）
- OTA 服务器监听 80 端口，向设备返回 WebSocket 地址
- 需要管理员权限（80 端口）

### 第三步：确认两个服务都在运行

```
终端1: WebSocket 音频服务器 (0.0.0.0:8000) ✓
终端2: OTA 配置服务器     (0.0.0.0:80)    ✓
```

## 端侧配置与烧录

### 修改 OTA URL

编辑 `xiaozhi-esp32/sdkconfig`，将 `CONFIG_OTA_URL` 改为 OTA 服务器地址：

```
CONFIG_OTA_URL="http://<电脑IP>/"
```

### 编译烧录

```bash
cd xiaozhi-esp32
idf.py build flash monitor
```

> **Windows 构建问题**：如果出现 `ninja: fatal: CreateProcess` 错误（命令行过长），
> 将项目复制到短路径（如 `C:\xz\esp32`）后重新编译。

### 设备启动流程

```
设备开机
  → 连接 WiFi
  → 请求 http://<电脑IP>/           (OTA 配置服务器，80端口)
  → 获取 {"websocket":{"url":"ws://<电脑IP>:8000/"}}
  → 存入 NVS
  → 连接 ws://<电脑IP>:8000/        (WebSocket 音频服务器，8000端口)
  → 发送 hello 握手
  → 服务端响应 hello
  → 语音交互开始
```

## 网络要求

- ESP32 设备和电脑必须在**同一局域网**（如同一手机热点）
- 电脑防火墙需放行 **80** 和 **8000** 端口
- 查看电脑 IP：`ipconfig`（Windows）

## 协议说明

### 握手

设备连接 WebSocket 后发送：
```json
{"type":"hello","version":1,"audio_params":{"format":"opus","sample_rate":16000,"channels":1,"frame_duration":60}}
```

服务端响应：
```json
{"type":"hello","transport":"websocket","audio_params":{"format":"opus","sample_rate":16000,"channels":1,"frame_duration":60},"session_id":"..."}
```

### 音频

- **上行**（设备→服务端）：Opus 编码，16kHz/单声道/60ms 帧，WebSocket 二进制帧
- **下行**（服务端→设备）：Opus 编码，同参数，WebSocket 二进制帧

### 控制消息（WebSocket 文本帧，JSON）

| type | state | 说明 |
|------|-------|------|
| `listen` | `detect` | 设备检测到唤醒词 |
| `listen` | `start` | 设备开始监听 |
| `listen` | `stop` | 设备停止监听 |
| `abort` | - | 用户打断，清空播放队列 |
| `tts` | `start` | TTS 开始播放 |
| `tts` | `stop` | TTS 停止播放 |

## 配置文件

### ClbowAgent/.env

```ini
# LLM
DOUBAO_LLM_API_KEY=...
DOUBAO_LLM_MODEL=doubao-1.5-lite-32k

# ASR（云端）
DOUBAO_ASR_APPID=...
DOUBAO_ASR_TOKEN=...
DOUBAO_ASR_CLUSTER=...

# TTS（云端）
DOUBAO_TTS_APPID=...
DOUBAO_TTS_TOKEN=...
DOUBAO_TTS_CLUSTER=...
```

### ClbowAgent/src/core/config.py 关键配置

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `ws_host` | `0.0.0.0` | WebSocket 监听地址 |
| `ws_port` | `8000` | WebSocket 监听端口 |
| `tts_output_sample_rate` | `16000` | 下行音频采样率 |
| `opus_frame_duration_ms` | `60` | Opus 帧时长（毫秒） |
| `upstream_sample_rate` | `16000` | 上行音频采样率 |