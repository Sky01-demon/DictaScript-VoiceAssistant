# 本机语音识别模型

本机已有模型复制在 `sensevoice-int8` 下，构建时只取 `model.int8.onnx`、`tokens.txt` 和 `silero_vad.onnx`，不使用链接。它们不写入 Git；在全新机器从源码构建前，请从有权使用的来源取得匹配的 SenseVoiceSmall int8、词表和 Silero VAD 文件。构建与首次启动均不会自动下载。

这是语音转文字组件，不是内置对话大模型。不要将这组模型随代码默认对外发布；来源与模型各自的分发许可需要另行核实。
