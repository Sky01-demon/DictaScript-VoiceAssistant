# 第三方语音模型来源与许可

本目录随原生发布包提供，不改变这些模型各自独立的许可条款。

## SenseVoiceSmall int8 ONNX

- 模型：SenseVoiceSmall（FunAudioLLM / SenseVoice，Alibaba Group / Tongyi Lab）。
- ONNX int8 导出：sherpa-onnx 项目发布的
  `csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17`
  （上游转换自 `FunAudioLLM/SenseVoice`）。
- 随发布包的文件与 SHA-256：
  - `model.int8.onnx`：`c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51`
  - `tokens.txt`：`f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc`
- 许可：FunASR Model Open Source License Agreement v1.1，Copyright (C) 2023
  Alibaba Group。完整文本见 `FunASR-MODEL_LICENSE.txt`。分发时保留来源、作者信息
  与模型名称。
- 上游参考：<https://github.com/modelscope/FunASR/blob/main/MODEL_LICENSE>、
  <https://huggingface.co/FunAudioLLM/SenseVoiceSmall>、
  <https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17>。

## Silero VAD

- 模型：Silero VAD（Silero Team）。
- 随发布包的文件与 SHA-256：
  - `silero_vad.onnx`：`9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6`
- 许可：MIT License，Copyright (c) 2020-present Silero Team。完整文本见
  `Silero-VAD-LICENSE.txt`。
- 上游参考：<https://github.com/snakers4/silero-vad>。
