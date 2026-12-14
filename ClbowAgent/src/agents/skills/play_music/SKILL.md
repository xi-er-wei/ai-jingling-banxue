---
name: play_music
description: 搜索、下载并播放指定的音乐。如果用户要求播放音乐、听歌，必须调用此工具。
type: code
parameters:
  type: object
  properties:
    song_name:
      type: string
      description: 必须是从用户的输入中提取出的具体歌曲名字或歌手名字（例如"稻香"、"周杰伦"等）。如果用户仅仅说了"播放音乐"、"我想听歌"而没有给出具体的歌名，绝不能把"播放音乐"当作歌名传入！此时你可以默认传入"热歌榜"或者"随机"。
  required:
    - song_name
---

# 技能：播放音乐

搜索、下载并播放指定音乐的执行型技能。

## 执行逻辑

1. 优先调用音乐 API（当前预留华为云音乐接口，未启用）
2. API 未命中时扫描本地曲库 `resources/music/` 随机播放兜底
3. 本地曲库为空时回退网络测试音频
4. 音频解码为 16kHz/16bit/单声道 PCM，音量降至 30% 保护喇叭
5. 返回 JSON 指令 `{"action": "play_music", "audio_file": ..., "message": ...}`，由调度器拦截播放

## 代码入口

同目录 `execute.py` 的 `execute(song_name)` 函数。