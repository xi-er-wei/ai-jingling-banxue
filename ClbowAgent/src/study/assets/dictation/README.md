# 听写交互提示音

`waiting.wav`：写好了吗？写好后说下一个，没听清可以说再听一遍。

`last.wav`：这是最后一个词。写好后说写好了，就能完成听写。没听清可以说再听一遍。

两份文件均为 16 kHz、16 bit、单声道 PCM WAV。单词原音频后间隔 350 毫秒播放提示，沿用同一播放标识；收到整段播放回执后才进入等待状态。重复当前词也会播放提示，不设置超时自动推进。

提示音由 Sherpa-ONNX 的 `vits-melo-tts-zh_en` 模型、speaker 0、语速 0.95 离线合成，运行听写时不需要模型、云端 TTS 或联网合成。原始模型来自 [MeloTTS-Chinese](https://huggingface.co/myshell-ai/MeloTTS-Chinese)，许可文件保存在本目录。

模型来源与用法：https://k2-fsa.github.io/sherpa/onnx/tts/pretrained_models/vits.html

重新生成时先将现有 WAV 移到备份目录，再在云端工程根目录运行：

```sh
python tools/generate_dictation_prompts.py --model-dir /path/to/vits-melo-tts-zh_en
```

生成工具需要 `sherpa-onnx`、`soundfile` 和 `ffmpeg`。模型文件只用于生成，不纳入源码或部署包。
