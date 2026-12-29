# 本机语音识别模型

模型文件放在 `sensevoice-int8` 下，构建时只取 `model.int8.onnx`、`tokens.txt` 和 `silero_vad.onnx`，不使用链接。它们不写入 Git；在全新机器从源码构建前，请从有权使用的来源取得匹配的 SenseVoiceSmall int8、词表和 Silero VAD 文件。构建与首次启动均不会自动下载。

这是语音转文字组件，不是内置对话大模型。SenseVoiceSmall 权重遵循 FunASR 模型开源协议 v1.1，Silero VAD 遵循 MIT 许可；署名、文件哈希与许可文本见 [third-party-models/README.md](../third-party-models/README.md)。源码仓库采用 Apache-2.0，但第三方模型的许可独立于项目许可，发布包须随附对应声明。
